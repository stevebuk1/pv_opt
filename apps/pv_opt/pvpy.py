# %%
from copy import copy
from datetime import datetime

import numpy as np
import pandas as pd
import requests
from numpy import isnan

OCTOPUS_PRODUCT_URL = r"https://api.octopus.energy/v1/products/"
AGILE_PREDICT_URL = r"https://agilepredict.com/api/"

TIME_FORMAT = "%d/%m %H:%M %Z"
MAX_ITERS = 3

AGILE_FACTORS = {
    "import": {
        "A": (0.21, 0, 13),
        "B": (0.20, 0, 14),
        "C": (0.20, 0, 12),
        "D": (0.22, 0, 13),
        "E": (0.21, 0, 12),
        "F": (0.21, 0, 12),
        "G": (0.21, 0, 12),
        "H": (0.21, 0, 12),
        "J": (0.22, 0, 12),
        "K": (0.22, 0, 12),
        "L": (0.23, 0, 11),
        "M": (0.20, 0, 13),
        "N": (0.21, 0, 13),
        "P": (0.24, 0, 12),
    },
    "export": {
        "A": (0.095, 1.09, 7.04),
        "B": (0.094, 0.78, 6.27),
        "C": (0.095, 1.30, 5.93),
        "D": (0.097, 1.26, 5.97),
        "E": (0.094, 0.77, 6.50),
        "F": (0.095, 0.87, 4.88),
        "G": (0.096, 1.10, 5.89),
        "H": (0.094, 0.93, 7.05),
        "J": (0.094, 1.09, 7.41),
        "K": (0.094, 0.97, 5.46),
        "L": (0.093, 0.83, 7.14),
        "M": (0.096, 0.72, 5.78),
        "N": (0.097, 0.90, 3.85),
        "P": (0.096, 1.36, 2.68),
    },
}

BOTTLECAP_DAVE = {
    "domain": "event",
    "tariff_code": "tariff_code",
    "rates": "current_day_rates",
}


# Tariff Class
# Calls "get octopus" to load the pricing information
# outputs self.unit.


def get_dt_hours(df: pd.DataFrame | pd.Series) -> pd.Series:
    df = pd.DataFrame(df)
    df["dt_hours"] = -df.index.diff(-1) / pd.Timedelta("60min")
    return df["dt_hours"].ffill()


class Tariff:
    def __init__(
        self,
        name,
        export=False,
        fixed=0,
        unit=0,
        valid_from=pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(hours=24),
        day=None,
        night=None,
        eco7=False,
        octopus=True,
        eco7_start="01:00",
        host=None,
        manual=False,
        tariff_tz=None,
        **kwargs,
    ) -> None:
        self.name = name
        self.host = host

        if host is None:
            self.log = print
            self.rlog = print
            self.tz = "Europe/London"
        else:
            self.log = host.log
            self.rlog = host.rlog
            self.tz = host.tz

        self.tariff_tz = tariff_tz if tariff_tz is not None else self.tz

        # SVB logging
        # self.log("")
        # self.log("Entered pv.Tariff")
        # self.log("name = ")
        # self.log(name)

        self.export = export
        self.eco7 = eco7
        self.area = kwargs.get("area", None)
        self.day_ahead = None
        self.agile_predict = None
        self.eco7_start = pd.Timestamp(eco7_start, tz="UTC")

        # Economy 7 off-peak start (UTC). Octopus does not publish this, so it can be set in
        # config.yaml as eco7_start (HH:MM). Falls back to 01:00 if missing or invalid.
        if host is not None:
            eco7_start = host.get_config("eco7_start", eco7_start)
        try:
            eco7_time = datetime.strptime(str(eco7_start), "%H:%M")
            self.eco7_start = pd.Timestamp(f"{eco7_time.hour:02d}:{eco7_time.minute:02d}", tz="UTC")
        except ValueError:
            self.log(f"WARNING: eco7_start '{eco7_start}' is not a valid HH:MM time. Using 01:00")
            self.eco7_start = pd.Timestamp("01:00", tz="UTC")

        self.manual = manual

        self.host.io_prices = {}

        # Try to find Octopus Intelligent/IOG rates from the Octopus Energy Integration
        # *before* touching the website - the public product catalog has been unreliable
        # for these tariffs (see BottlecapDave #1708), while the Integration's own
        # rates entities give correct, personalised, dispatch-aware pricing directly.


        if ("INTELLI" in name or "IOG" in name) and not self.export:
            if self.host.get_config("octopus_auto"):
                try:
                    self.log(f"    Trying to find Octopus Intelligent Entities from Octopus Energy Integration:")
                    self.host.octopus_import_entity = [
                        name
                        for name in self.host.get_state_retry(BOTTLECAP_DAVE["domain"]).keys()
                        if (
                            "octopus_energy_electricity" in name
                            and BOTTLECAP_DAVE["rates"] in name
                            and not "export" in name
                        )
                    ]
                    self.rlog(f"      Octopus Intelligent Import Entity found: {self.host.octopus_import_entity}")

                    self.host.io_prices = self.host.get_io_tariffs(self.host.octopus_import_entity[0])
                    # self.host.io_prices = self.host.get_io_tariffs(self.host.octopus_import_entity)        # Error forcing: failure to load prices

                except Exception as e:
                    self.log(f"{e.__traceback__.tb_lineno}: {e}", level="ERROR")
                    self.log(
                        "Failed to find Octopus Intellgient tariffs from Octopus Energy Integration, extra IO slots will not be loaded",
                        level="WARNING",
                    )

        if octopus:
            self.get_octopus_from_website(**kwargs)
            # self.log("")
            # self.log("Returned from get_octopus_from_website")
        else:

            if self.manual:
                self.unit = unit
                self.fixed = fixed
            else:
                self.fixed = [{"value_inc_vat": fixed, "valid_from": valid_from}]
                self.unit = [{"value_inc_vat": unit, "valid_from": valid_from}]
                if eco7:
                    self.day = [{"value_inc_vat": day, "valid_from": valid_from}]
                    self.night = [{"value_inc_vat": night, "valid_from": valid_from}]



    def _oct_time(self, d):
        # print(d)
        return datetime(
            year=pd.Timestamp(d).year,
            month=pd.Timestamp(d).month,
            day=pd.Timestamp(d).day,
        )

    def get_octopus_from_website(self, **kwargs):
        code = self.name
        product = code[5:-2]
        self.eco7 = code[:4] == "E-2R"
        self.area = code[-1]

        params = {
            "page_size": 500,
            "order_by": "period",
        } | {
            k: self._oct_time(kwargs.get(k, None))
            for k in ["period_from", "period_to"]
            if kwargs.get(k, None) is not None
        }

        if not self.export:
            url = f"{OCTOPUS_PRODUCT_URL}{product}/electricity-tariffs/{code}/standing-charges/"
            self.fixed = [
                x
                for x in requests.get(url, params=params).json()["results"]
                if x["payment_method"] != "NON_DIRECT_DEBIT"
            ]
            if not self.fixed:
                raise ValueError(
                    f"Octopus API returned no standing-charges for tariff '{code}' (product '{product}'). URL: {url}"
                )

        if self.eco7:
            url = f"{OCTOPUS_PRODUCT_URL}{product}/electricity-tariffs/{code}/day-unit-rates/"

            self.day = [
                x for x in requests.get(url, params=params).json()["results"] if x["payment_method"] == "DIRECT_DEBIT"
            ]
            url = f"{OCTOPUS_PRODUCT_URL}{product}/electricity-tariffs/{code}/night-unit-rates/"
            self.night = [
                x for x in requests.get(url, params=params).json()["results"] if x["payment_method"] == "DIRECT_DEBIT"
            ]
            self.unit = self.day

        elif not self.export and len(self.host.io_prices) > 0:
            # Intelligent Octopus Go / IOG: use the Octopus Energy Integration's own
            # rates directly rather than the public product catalog, which has been
            # unreliable for this tariff type.
            self.log(
                "    Using rates from Octopus Energy Integration directly for Intelligent tariff "
                "(skipping public product-catalog lookup)"
            )
            self.unit = [
                {"valid_from": ts.isoformat(), "value_inc_vat": v} for ts, v in self.host.io_prices.items()
            ]
        else:
            url = f"{OCTOPUS_PRODUCT_URL}{product}/electricity-tariffs/{code}/standard-unit-rates/"
            self.unit = requests.get(url, params=params).json()["results"]
            if not self.unit:
                raise ValueError(
                    f"Octopus API returned no standard-unit-rates for tariff '{code}' (product '{product}'). URL: {url}"
                )

            
            # SVB logging
            # self.log("")
            # self.log("Printing self.unit")
            # self.log(self.unit)
            # self.log("")

    def __str__(self):
        if self.export:
            str = f"Export Tariff: {self.name}"
        else:
            str = f"Import Tariff: {self.name}"

        if self.eco7:
            str += " [Economy 7]"

        return str

    def start(self):
        if self.manual:
            return pd.Timestamp("2020-01-01", tz=self.tz)
        else:
            return min([pd.Timestamp(x["valid_from"]) for x in self.unit])

    def end(self):
        if self.manual:
            return pd.Timestamp.now(tz=self.tz)
        else:
            return max([pd.Timestamp(x["valid_to"]) for x in self.unit])

    def to_df(self, start=None, end=None, **kwargs):
        if self.host.debug and "V" in self.host.debug_cat:
            self.log(f">>> {self.name}")
            self.log(f">>> Start: {start.strftime(TIME_FORMAT)} End: {end.strftime(TIME_FORMAT)}")

        time_now = pd.Timestamp.now(tz="UTC")

        if start is None:
            if self.eco7:
                start = min([pd.Timestamp(x["valid_from"]) for x in self.day])

            elif self.manual:
                start = pd.Timestamp.now(tz=self.tz).floor("1D")

            else:
                start = min([pd.Timestamp(x["valid_from"]) for x in self.unit])

        if end is None:
            end = pd.Timestamp.now(tz=start.tzinfo).ceil("30min")

        use_day_ahead = kwargs.get("day_ahead", ((start > time_now) or (end > time_now)))

        if self.eco7:
            df = pd.concat(
                [pd.DataFrame(x).set_index("valid_from")["value_inc_vat"] for x in [self.day, self.night]],
                axis=1,
            ).set_axis(["unit", "Night"], axis=1)
            df.index = pd.to_datetime(df.index)
            df = df.sort_index()
            df = df.reindex(
                index=pd.date_range(
                    min([pd.Timestamp(x["valid_from"]) for x in self.day]),
                    end,
                    freq="30min",
                )
            ).ffill()
            eco7_t0 = self.eco7_start.time()
            eco7_t1 = (self.eco7_start + pd.Timedelta(7, "hours")).time()
            if eco7_t0 < eco7_t1:
                mask = (df.index.time >= eco7_t0) & (df.index.time < eco7_t1)
            else:  # Off-peak window runs past midnight
                mask = (df.index.time >= eco7_t0) | (df.index.time < eco7_t1)
            
            df.loc[mask, "unit"] = df.loc[mask, "Night"]
            df = df["unit"].loc[start:end]

        elif self.manual:
            local_start = start.tz_convert(self.tariff_tz).floor("1D")
            local_end = end.tz_convert(self.tariff_tz).ceil("1D")
            df = (
                pd.concat(
                    [
                        pd.DataFrame(
                            index=[midnight + pd.Timedelta(f"{x['period_start']}:00") for x in self.unit],
                            data=[{"unit": x["price"]} for x in self.unit],
                        ).sort_index()
                        for midnight in pd.date_range(
                            local_start - pd.Timedelta("1D"),
                            local_end,
                            freq="1D",
                        )
                    ]
                )
                .resample("30min")
                .ffill()
                .loc[start:end]
            )
            df.index = df.index.tz_convert("UTC")

        else:
            df = pd.DataFrame(self.unit).set_index("valid_from")["value_inc_vat"]
            df.index = pd.to_datetime(df.index)
            df = df.sort_index()
            if "AGILE" in self.name and use_day_ahead:
                if self.agile_predict is None:
                    self.agile_predict = self._get_agile_predict()

                if self.agile_predict is not None:
                    df = pd.concat(
                        [
                            df,
                            self.agile_predict.loc[df.index[-1] + pd.Timedelta("30min") : end],
                        ]
                    )

            # If the index frequency >30 minutes so we need to just extend it
            if len(df) > 1:
                last_dt_hours = (df.index[-1] - df.index[-2]).total_seconds() / 3600
            else:
                last_dt_hours = np.inf

            # self.log(f"{self.name:30s} {last_dt_hours:10.1f}")
            if last_dt_hours == 0.5:
                # This is half hourly data like Agile
                i = 0
                while df.index[-1] < end and i < 7:
                    i += 1
                    extended_index = pd.date_range(
                        df.index[-1] + pd.Timedelta(30, "minutes"),
                        df.index[-1] + pd.Timedelta(24, "hours"),
                        freq="30min",
                    )
                    dfx = pd.concat([df, pd.DataFrame(index=extended_index)]).shift(48).loc[extended_index[0] :]
                    df = pd.concat([df, dfx])
                    df = df[df.columns[0]]
                df = df.loc[start:end]

            elif last_dt_hours > 24:
                # This isn't a daily tariff so just extend it
                newindex = pd.date_range(df.index[0], end, freq="30min")
                df = df.reindex(index=newindex).ffill().loc[start:]

            else:
                # This is a daiy tariff but doesn't have 30 minute data from Octopus (ie Flux/Go)
                dfx = df.loc[df.index[-1] - pd.Timedelta(hours=23, minutes=59) :].copy()
                dfx.index += pd.Timedelta(hours=24)
                df2 = pd.concat([df, dfx])
                newindex = pd.date_range(start - pd.Timedelta(hours=24), end, freq="30min")
                df = df2.reindex(index=newindex).ffill().loc[start:]

            df.name = "unit"

            # SVB logging
            # self.log("")
            # self.log("Printin df just before concat.....")
            # self.log(df.to_string())

            # SVB #
            # It is at this point that df now looks like the Dataframe that compare_tariffs loads. This is the point
            # to overwrite the Df with IOG data from the BottlecapDave integration, loaded in pv_opt.py and passed in here via self.host.io_prices.
            # (SVB Note: io_prices should be passed in via Class, but I cannot figure out the structure of Tariff and Contract Classes to do this)

            if len(self.host.io_prices) > 0 and ("INTELLI" in self.name or "IOG" in self.name):
                # Add IO slot prices as a column to dataframe.
                df = pd.concat([df, self.host.io_prices], axis=1).set_axis(["unit", "io_unit"], axis=1)

                df = df.dropna(subset=["unit"])  # Drop Nans
                # The OE integration's rates are authoritative wherever it has a value, in either
                # direction: a cancelled IO slot must be able to raise the price back to standard.
                mask = df["io_unit"].notna()
                df.loc[mask, "unit"] = df.loc[mask, "io_unit"]
                # Overwrite unit (prices from website) with io_unit (prices from OE integration) if in an IOslot.
                df = df.drop(["io_unit"], axis=1)  # remove IO prices column

                # SVB logging
                # self.log("To_df, Printing result")
                # self.log(df.to_string())

        # Add a column "fixed" for the standing charge.
        if not self.export:
            if not self.manual:
                x = pd.DataFrame(self.fixed).set_index("valid_from")["value_inc_vat"].sort_index()
                x.index = pd.to_datetime(x.index)
                newindex = pd.date_range(x.index[0], df.index[-1], freq="30min")
                x = x.reindex(newindex).sort_index()
                x = x.ffill().loc[df.index[0] :]
            else:
                x = pd.DataFrame(index=df.index, data={"fixed": self.fixed})

            df = pd.concat([df, x], axis=1).set_axis(["unit", "fixed"], axis=1)
            mask = df.index.time != pd.Timestamp("00:00", tz="UTC").time()
            df.loc[mask, "fixed"] = 0

        df = pd.DataFrame(df)
        # SVB logging
        # self.log("")
        # self.log("Printing final result of to_df.....")
        # self.log(df.to_string())

        # Update for Octopus Savings Events if they exist
        if (self.host is not None) and ("unit" in df.columns):
            events = self.host.saving_events
            for id in events:
                event_start = pd.Timestamp(events[id]["start"]).floor("30min")
                event_end = pd.Timestamp(events[id]["end"]).ceil("30min")
                event_value = int(events[id]["octopoints_per_kwh"]) / 8

                if self.host.debug and "Z" in self.host.debug_cat:
                    self.log("Savings Events debugging")
                    self.log("")
                    self.log(f"start = {start}")
                    self.log(f"end = {end}")
                    self.log(f"event_start = {event_start}")
                    self.log(f"event_end = {event_end}")

                # convert event_start and event_end to UTC
                event_start = event_start.tz_convert("UTC")
                event_end = event_end.tz_convert("UTC")

                if self.host.debug and "Z" in self.host.debug_cat:
                    self.log("After UTC conversion")
                    self.log(f"event_start = {event_start}")
                    self.log(f"event_end = {event_end}")

                if event_start <= end and event_end > start and event_value > 0:
                    event_start = max(event_start, start)
                    event_end = min(event_end - pd.Timedelta(30, "minutes"), end)

                    if self.host.debug and "Z" in self.host.debug_cat:
                        self.log("Recalculating event_start and event_end")
                        self.log("")
                        self.log(f"event_start = {event_start}")
                        self.log(f"event_end = {event_end}")
                        self.log(f"event_value = {event_value}")

                    df.loc[event_start:event_end, "unit"] += event_value

        # Update for Free Electricity Events if they exist
        # Import only - export is still paid at the normal rate during a Power Up session

        if (self.host is not None) and ("unit" in df.columns) and (not self.export):
            events = self.host.free_electricity_events

            for id in events:
                event_start = pd.Timestamp(events[id]["start"]).floor("30min")
                event_end = pd.Timestamp(events[id]["end"]).ceil("30min")

                if self.host.debug and "Z" in self.host.debug_cat:
                    self.log("Free Electricity Events debugging")
                    self.log("")
                    self.log(f"start = {start}")
                    self.log(f"end = {end}")
                    self.log(f"event_start = {event_start}")
                    self.log(f"event_end = {event_end}")

                # convert event_start and event_end to UTC
                event_start = event_start.tz_convert("UTC")
                event_end = event_end.tz_convert("UTC")

                if self.host.debug and "Z" in self.host.debug_cat:
                    self.log("After UTC conversion")
                    self.log(f"event_start = {event_start}")
                    self.log(f"event_end = {event_end}")

                if event_start <= end and event_end > start:
                    event_start = max(event_start, start)
                    event_end = min(event_end - pd.Timedelta(30, "minutes"), end)

                    if self.host.debug and "Z" in self.host.debug_cat:
                        self.log("Recalculating event_start and event_end")
                        self.log("")
                        self.log(f"event_start = {event_start}")
                        self.log(f"event_end = {event_end}")
                        # self.log(f"event_value = {event_value}")

                    # Set import cost to zero on Free electricity sessions
                    # Note - this is a simplification, as free use is only over and above normal use
                    # BottlecapDave can work out what the threshold for this actually is
                    df.loc[event_start:event_end, "unit"] = 0

        return df

    def _get_agile_predict(self):
        url = f"{AGILE_PREDICT_URL}{self.area}?days=2&high_low=false"
        try:
            r = requests.get(url)
            r.raise_for_status()  # Raise an exception for unsuccessful HTTP status codes

        except requests.exceptions.RequestException as e:
            return

        df = pd.DataFrame(r.json()[0]["prices"]).set_index("date_time")
        df.index = pd.to_datetime(df.index, utc=True)
        return df["agile_pred"]

    def get_day_ahead(self, start):
        url = "https://www.nordpoolgroup.com/api/marketdata/page/325?currency=GBP"

        try:
            r = requests.get(url)
            r.raise_for_status()  # Raise an exception for unsuccessful HTTP status codes

        except requests.exceptions.RequestException as e:
            return

        index = []
        data = []
        for row in r.json()["data"]["Rows"]:
            str = ""
            # pprint.pprint(row)

            for column in row:
                if isinstance(row[column], list):
                    for i in row[column]:
                        if i["CombinedName"] == "CET/CEST time":
                            if len(i["Value"]) > 10:
                                time = f"T{i['Value'][:2]}:00"
                                # print(time)
                        else:
                            if len(i["Name"]) > 8:
                                try:
                                    # self.log(time, i["Name"], i["Value"])
                                    data.append(float(i["Value"].replace(",", ".")))
                                    index.append(
                                        pd.Timestamp(
                                            i["Name"].split("-")[2]
                                            + "-"
                                            + i["Name"].split("-")[1]
                                            + "-"
                                            + i["Name"].split("-")[0]
                                            + " "
                                            + time
                                        )
                                    )
                                except:
                                    pass

        price = pd.Series(index=index, data=data).sort_index()
        price.index = price.index.tz_localize("CET")
        price.index = price.index.tz_convert("UTC")
        price = price[~price.index.duplicated()]
        return price.resample("30min").ffill().loc[start:]


class InverterModel:
    """Describes the inverter

    Attributes:
        inverter_efficiency: A float describing the DC-AC efficiency of the inverter.
        charger_efficiency: A float describing the AC-DC efficiency of the inverter.
        inverter_loss: An int describing the internal power consumption of the inverter at zero load.
        inverter_power: An int describing the DC-AC power of the inverter.
        charger_power: An int describing the AC-CC power of the inverter.
    """

    def __init__(
        self,
        inverter_efficiency: float = 0.97,
        charger_efficiency: float = 0.91,
        inverter_loss: int = 100,
        inverter_power: int = 3000,
        charger_power: int = 3500,
    ) -> None:
        self.inverter_efficiency = inverter_efficiency
        self.charger_efficiency = charger_efficiency
        self.inverter_power = inverter_power
        self.charger_power = charger_power
        self.inverter_loss = inverter_loss

    def __str__(self):
        pass

    # def calibrate(self, data, **kwargs):
    #     cols = {k: kwargs.get(k, k) for k in ["solar", "consumption", "grid", "battery", "soc"]}

    #     # Cealculate inverter efficiency when no grid flow
    #     mask = (data[cols["grid"]] <= 0) & (data[cols["battery"]] >= 0)
    #     x = (data[cols["battery"]] + data[cols["solar"]])[mask]
    #     y = (data[cols["consumption"]] - data[cols["grid"]])[mask]
    #     print(sum(mask))
    #     plt.scatter(x, y)

    #     slope, intercept, r_value, p_value, std_err = linregress(x, y)

    #     self.inverter_efficiency = slope
    #     self.inverter_loss = -intercept

    #     return mask


class BatteryModel:
    """Describes the battery system attached to the inverter

    Attributes:
        capacity: An integer describing the Wh capacity of the battery.
        max_dod: A float describing the maximum depth of discharge of the battery.
        current_limit_amps: An int describing the maximum amps at which the battery can charge/discharge.
        voltage: An int describing the voltage of the battery system.
    """

    def __init__(
        self,
        capacity: int,
        max_dod: float = 0.15,
        current_limit_amps: int = 100,
        voltage: int = 50,
        charger_power: int = None,
    ) -> None:
        self.capacity = capacity
        self.max_dod = max_dod
        self.current_limit_amps = current_limit_amps
        self.voltage = voltage
        self.charger_power = charger_power

    def __str__(self):
        pass

    @property
    def max_charge_power(self) -> int:
        """returns the maximum watts at which the battery can charge."""
        try:
            max_charge_power = self.current_limit_amps * self.voltage
        except:
            # No self.log in this class
            #self.log(
            #    f"Unable to calculate max_charge_power from current limit {self.current_limit_amps} x voltage {self.voltage}",
            #    level="WARINING",
            #)
            max_charge_power = 100000
        return max_charge_power

    @property
    def max_discharge_power(self) -> int:
        """returns the maximum watts at which the battery can discharge."""
        if self.charger_power is not None:
            return min(self.max_charge_power, self.charger_power)
        return self.max_charge_power


class OctopusAccount:
    def __init__(self, account_number, api_key) -> None:
        self.account_number = account_number
        self.api_key = api_key

    def __str__(self):
        str = f"Account Number: {self.account_number}\n"
        str += f"API Key: {self.api_key}"


# Contract Class.
# Has the tariff code passed in, or gets it from your Octopus Account using your Octopus Account details
# Also contains the function net_cost, which calculates cost based on predicted power flows.
# No other functions.
class Contract:
    def __init__(
        self,
        name: str,
        imp: Tariff = None,
        exp: Tariff = None,
        octopus_account: OctopusAccount = None,
        host=None,
    ) -> None:

        self.name = name
        self.host = host
        if self.host:
            self.log = host.log
            self.rlog = host.rlog
            self.tz = host.tz
        else:
            self.log = print
            self.rlog = print
            self.tz = "Europe/London"

        if imp is None and octopus_account is None:
            raise ValueError("Either a named import tariff or Octopus Account details much be provided")

        self.tariffs = {}

        if octopus_account is None:
            self.tariffs["import"] = imp
            self.tariffs["export"] = exp

        else:
            url = f"https://api.octopus.energy/v1/accounts/{octopus_account.account_number}/"
            self.rlog(f"Connecting to {url}")
            try:
                r = requests.get(url, auth=(octopus_account.api_key, ""))
                r.raise_for_status()  # Raise an exception for unsuccessful HTTP status codes

            except requests.exceptions.RequestException as e:
                self.rlog(f"HTTP error occurred: {e}")
                self.tariffs["import"] = None
                return

            self.host.mpans = r.json()["properties"][0]["electricity_meter_points"]
            for mpan in self.mpans:
                self.redact_patterns.append(mpan["mpan"])

            for mpan in self.host.mpans:
                self.rlog(f"Getting details for MPAN {mpan['mpan']}")
                df = pd.DataFrame(mpan["agreements"])
                df = df.set_index("valid_from")
                df.index = pd.to_datetime(df.index)
                df = df.sort_index()
                tariff_code = df["tariff_code"].iloc[-1]

                self.rlog(f"Retrieved most recent tariff code {tariff_code}")
                if mpan["is_export"]:
                    self.tariffs["export"] = Tariff(tariff_code, export=True, host=self.host)
                else:
                    self.tariffs["import"] = Tariff(tariff_code, host=self.host)

            if self.tariffs["import"] is None:
                e = "Either a named import tariff or valid Octopus Account details much be provided"
                self.rlog(e, level="ERROR")
                raise ValueError(e)

    def __str__(self):
        str = f"Contract: {self.name}\n"
        str += f'{"-"*(11 + len(self.name))}\n\n'
        for tariff in self.tariffs:
            str += f"{tariff.__str__()}\n"
        return str

    def net_cost(self, grid_flow, sum=True, decimals=1, **kwargs):
        if len(grid_flow) == 0:
            return pd.Series()

        grid_import = kwargs.pop("grid_import", "grid_import")
        grid_export = kwargs.pop("grid_export", "grid_export")
        grid_col = kwargs.pop("grid_col", "grid")
        start = grid_flow.index[0]
        end = grid_flow.index[-1]

        # SVB debugging
        # self.log(f">>>Net Cost: Start = {start}, End = {end}")

        if (
            isinstance(grid_flow, pd.DataFrame)
            and (grid_export in grid_flow.columns)
            and (grid_import in grid_flow.columns)
        ):
            grid_imp = grid_flow[grid_import]
            grid_exp = grid_flow[grid_export]
        else:
            if isinstance(grid_flow, pd.DataFrame):
                grid_flow = grid_flow[grid_col]

            grid_imp = grid_flow.clip(0)
            grid_exp = grid_flow.clip(upper=0)

        dt = get_dt_hours(grid_flow)

        # imp_df = self.tariffs["import"].to_df(start, end, **kwargs)
        imp_df = self.tariffs["import"].to_df(start=start.floor("30min"), end=end, **kwargs)
        imp_df.index = [start] + list(imp_df.index[1:])

        # SVB logging
        # self.log("dt = ")
        # self.log(f"\n{dt.to_string()}")
        # self.log("imp_df = ")
        # self.log(f"\n{imp_df.to_string()}")
        # self.log("grid_imp = ")
        # self.log(f"\n{grid_imp.to_string()}")
        # self.log("grid_exp = ")
        # self.log(f"\n{grid_exp.to_string()}")

        nc = imp_df["fixed"]
        nc += imp_df["unit"] * grid_imp / 1000 * dt

        axle_event = getattr(self.host, "axle_event", None)

        if self.tariffs["export"] is not None:
            exp_df = self.tariffs["export"].to_df(start=start.floor("30min"), end=end, **kwargs)
            exp_df.index = [start] + list(exp_df.index[1:])
        elif axle_event is not None:
            exp_df = pd.DataFrame({"unit": 0.0, "fixed": 0.0}, index=imp_df.index)
        else:
            exp_df = None

        if exp_df is not None:
            if axle_event is not None:
                axle_rate_p = self.host.get_config("axle_export_rate_p")
                event_start = axle_event["start"].floor("30min")
                event_end = axle_event["end"].ceil("30min")
                mask = (exp_df.index >= event_start) & (exp_df.index < event_end)
                exp_df.loc[mask, "unit"] += axle_rate_p

            nc += exp_df["unit"] * grid_exp / 1000 * dt

        if kwargs.get("log") and (self.host.debug and "F" in self.host.debug_cat):
            self.rlog(f">>> Import{self.tariffs['import'].to_df(start,end).to_string()}")
            self.rlog(f">>> Export{self.tariffs['export'].to_df(start,end).to_string()}")

        if self.host.debug and "F" in self.host.debug_cat:
            self.log("")
            self.log(">>> Return from net_cost routine")
            self.log(f">>> net_cost returned is {nc}")

        # SVB logging
        # self.log("nc.sum = ")
        # self.log(nc.sum().round(decimals))
        # self.log("nc = ")
        # self.log(f"\n{nc.to_string()}")

        if sum:
            return nc.sum().round(decimals)
        else:
            return nc

    def prices(self, start=None, end=None):
        prices = pd.concat(
            [
                self.tariffs[direction].to_df(start=start.floor("30min"), end=end)["unit"]
                for direction in self.tariffs
                if self.tariffs[direction] is not None
            ],
            axis=1,
        )

        prices.index = [start] + list(prices.index[1:])

        return prices


class PVsystemModel:
    def __init__(self, name: str, inverter: InverterModel, battery: BatteryModel, host=None) -> None:
        self.name = name
        self.inverter = inverter
        self.battery = battery
        self.host = host
        if host:
            self.log = host.log
            self.tz = host.tz
        else:
            self.log = print
            self.tz = "Europe/London"
        self.prices = None
        self.static_flows = None
        self.solar_id = "solar"
        self.consumption_id = "consumption"
        self.flows = None
        self.contract = None

    def __str__(self):
        pass

    def calculate_flows(self, slots=[], solar_id="solar", consumption_id="consumption", **kwargs):
        # solar = self.static_flows[solar_id]
        # consumption = self.static_flows[consumption_id]

        self.flows = self.static_flows.copy()[[solar_id, consumption_id]].set_axis(["solar", "consumption"], axis=1)
        self.flows["dt_hours"] = get_dt_hours(self.flows)
        self.flows["batt_grid_req"] = self.flows["consumption"] - self.flows["solar"]
        self.flows["forced"] = 0
        self.flows["battery_temp"] = self.flows["consumption"] - self.flows["solar"]
        # forced_charge = pd.Series(index=self.flows.index, data=0)

        if len(slots) > 0:
            timed_slot_flows = pd.Series(index=self.flows.index, data=0)

            for t, c in slots:
                if not isnan(c):
                    timed_slot_flows.loc[t] += int(c)

            chg_mask = timed_slot_flows != 0
            # self.flows["battery_temp"][chg_mask] = -timed_slot_flows[chg_mask]
            # self.flows["forced"][chg_mask] = timed_slot_flows[chg_mask]

            self.flows.loc[chg_mask, "battery_temp"] = -timed_slot_flows[chg_mask]
            self.flows.loc[chg_mask, "forced"] = timed_slot_flows[chg_mask]

        chg = [self.initial_soc / 100 * self.battery.capacity]

        for idx in self.flows.index:
            flow = self.flows["battery_temp"].loc[idx]
            dt_hours = self.flows["dt_hours"].loc[idx]

            if flow > 0:
                flow = flow / self.inverter.inverter_efficiency
            else:
                flow = flow * self.inverter.charger_efficiency

            chg.append(
                round(
                    max(
                        [
                            min(
                                [
                                    chg[-1] - flow * dt_hours,
                                    self.battery.capacity,
                                ]
                            ),
                            self.battery.max_dod * self.battery.capacity,
                        ]
                    ),
                    1,
                )
            )

        self.flows["chg"] = chg[:-1]
        self.flows["chg"] = self.flows["chg"].ffill()
        self.flows["chg_end"] = chg[1:]
        self.flows["chg_end"] = self.flows["chg_end"].bfill()
        self.flows["battery"] = pd.Series(chg).diff(-1)[:-1].to_list()
        self.flows["battery"] /= self.flows["dt_hours"]
        self.flows.loc[self.flows["battery"] > 0, "battery"] = (
            self.flows["battery"] * self.inverter.inverter_efficiency
        )
        self.flows.loc[self.flows["battery"] < 0, "battery"] = self.flows["battery"] / self.inverter.charger_efficiency
        self.flows["grid"] = (self.flows["batt_grid_req"] - self.flows["battery"]).round(0)
        # Cap export to inverter output limit (negative grid = export)
        self.flows["grid"] = self.flows["grid"].clip(lower=-self.inverter.inverter_power)
        self.flows["soc"] = (self.flows["chg"] / self.battery.capacity) * 100
        self.flows["soc_end"] = (self.flows["chg_end"] / self.battery.capacity) * 100

        self.flows.drop(columns=["battery_temp"])


        if self.prices is not None:
            self.flows = pd.concat(
                [self.flows, self.prices],
                axis=1,
            )

    @property
    def net_cost(self):
        if self.flows is not None:
            return self.contract.net_cost(self.flows)

    def optimised_force(
        self,
        log=True,
        discharge=False,
        max_iters=MAX_ITERS,
    ):

        if log and (self.host.debug and "B" in self.host.debug_cat):
            self.log("Called optimised_force")

        start = self.static_flows.index[0]
        end = self.static_flows.index[-1]

        self.prices = self.contract.prices(start=start, end=end)
        self.prices = self.prices.set_axis(
            [t for t in self.contract.tariffs.keys() if self.contract.tariffs[t] is not None],
            axis=1,
        )

        # Inject Axle VPP export rate into prices for event slots so the optimiser
        # correctly values the event and plans a charge-up beforehand.

        if self.host is not None and self.host.axle_event is not None:
            axle_rate_p = self.host.get_config("axle_export_rate_p")
            event_start = self.host.axle_event["start"].floor("30min")
            event_end = self.host.axle_event["end"].ceil("30min")
            mask = (self.prices.index >= event_start) & (self.prices.index < event_end)
            if mask.any():
                if "export" not in self.prices.columns:
                    self.prices["export"] = 0.0
                self.prices.loc[mask, "export"] += axle_rate_p


        if log and (self.host.debug and "B" in self.host.debug_cat):
            self.log("")
            self.log("Prices is")
            self.log(f"\n{self.prices.to_string()}")
            self.log("")

        if log:
            self.log(
                f"Optimiser prices loaded for period {self.prices.index[0].strftime(TIME_FORMAT)} - {self.prices.index[-1].strftime(TIME_FORMAT)}"
            )

        self.calculate_flows()
        self.base_cost = self.net_cost
        self.best_cost = self.base_cost
        self.net_costs = [self.base_cost]

        if log:
            self.log(f"Base cost:  {self.base_cost}")

        # Run high cost swaps ignoring export pricing, then with real export pricing.
        # Keep whichever produces the lower cost.

        real_export_prices = self.prices["export"].copy()

        self.prices["export"] = 0

        if log:
            self.log("")
            self.log("High Cost Usage Swaps (export prices excluded/ignored)")
            self.log("---------------------")
            self.log("")

        self._high_cost_swaps(log=log)
        slots_no_export = list(self.slots)
        cost_no_export = self.best_cost

        # Reset state fully before second run
        self.calculate_flows()
        self.base_cost = self.net_cost
        self.best_cost = self.base_cost
        self.slots = []

        self.prices["export"] = real_export_prices

        if log:
            self.log("")
            self.log("High Cost Usage Swaps (export prices included)")
            self.log("---------------------")
            self.log("")

        self._high_cost_swaps(log=log)
        slots_with_export = list(self.slots)
        cost_with_export = self.best_cost
        
        if cost_no_export < cost_with_export:
            if log:
                self.log(f"High Cost Swaps: export-unaware plan is cheaper than export-aware plan ({cost_no_export:.1f}p vs {cost_with_export:.1f}p), using that")
            self.slots = slots_no_export
            self.best_cost = cost_no_export
        else:
            if log:
                self.log(f"High Cost Swaps: export-aware plan ({cost_with_export:.1f})p is cheaper or equal to than export-unaware plan ({cost_no_export:.1f}p), using that")
            self.slots = slots_with_export
            self.best_cost = cost_with_export

        self.calculate_flows(slots=self.slots)

        # Only do the rest if there is an export tariff:
        # self.log(f"Sum of Export Prices = {prices['export'].sum()}")
        if self.prices["export"].sum() > 0:
            j = 0
        else:
            j = max_iters

        self.slots_added = 999

        while (self.slots_added > 0) and (j < max_iters):
            j += 1
            # No need to iterate if this is charge only
            if not discharge:
                j += max_iters

            self._low_cost_charging(log=log)

            if log:
                self.log(f"Iteration {j:2d}: Slots added: {self.slots_added:3d}")

            if discharge:
                self._discharging(log=log)

        self.calculate_flows(slots=self.slots)

        # If discharge is enabled, also try fill_first and keep whichever is cheaper
        if discharge:
            slots_normal = list(self.slots)
            cost_normal = self.best_cost

            # Reset and re-run with fill_first
            self.calculate_flows()
            self.base_cost = self.net_cost
            self.best_cost = self.base_cost
            self.slots = []
            self.slots_added = 999
            j = 0

            while (self.slots_added > 0) and (j < max_iters):
                j += 1
                self._low_cost_charging(log=False)
                self._discharging(log=False, fill_first=True)

            self.calculate_flows(slots=self.slots)
            cost_fill_first = self.best_cost

            if log:
                self.log("Running Discharging, but with filling slots first ('Fill First')")

            if cost_normal <= cost_fill_first:
                if log:
                    self.log(f"    Standard discharge is cheaper ({cost_normal:.1f}p vs {cost_fill_first:.1f}p), using that")
                self.slots = slots_normal
                self.best_cost = cost_normal
                self.calculate_flows(slots=self.slots)
            else:
                if log:
                    self.log(f"    Fill first discharge is cheaper ({cost_fill_first:.1f}p vs {cost_normal:.1f}p), using that")

        self._charge_to_100(log=log)


        # df.index = pd.to_datetime(df.index)

        if (not self.host.get_config("allow_cyclic")) and (len(self.slots) > 0) and discharge:
            if log:
                self.log("")
                self.log("Removing cyclic charge/discharge")
            a = self.flows["forced"][self.flows["forced"] != 0].to_dict()
            new_slots = [(k, a[k]) for k in a]

            if len(new_slots) <= 1:
                # Nothing to pair against - a single isolated forced slot can't be cyclic
                revised_slots = list(new_slots)
            else:
                revised_slots = []
                skip_flag = False
                for i, x in enumerate(zip(new_slots[:-1], new_slots[1:])):

                    if (
                        (int(x[0][1]) == self.inverter.charger_power)
                        & (int(-x[1][1]) == self.inverter.charger_power)
                        & (x[1][0] - x[0][0] == pd.Timedelta("30min"))
                    ):
                        skip_flag = True
                        if log:
                            self.log(
                                f"  Skipping slots at {x[0][0].strftime(TIME_FORMAT)} ({x[0][1]}W) and {x[1][0].strftime(TIME_FORMAT)} ({x[1][1]}W)"
                            )
                    elif skip_flag:
                        skip_flag = False
                    else:
                        revised_slots.append(x[0])
                        if i == len(new_slots) - 2:
                            revised_slots.append(x[1])

            self.calculate_flows(slots=revised_slots)

            best_cost_new = self.net_cost
            if log:
                self.log(f"  Net cost revised from {self.best_cost:0.1f}p to {best_cost_new:0.1f}p")
            slots = revised_slots
            # self.flows.index = pd.to_datetime(df.index)
        return self.flows

    def _search_window(self, df: pd.DataFrame, available: pd.Series, max_slot):
        # Need to check why this .iloc[:-1] is here....
        x = df.loc[: max_slot - pd.Timedelta("30min")].copy()
        if len(x) > 0:
            x = x[available.loc[: max_slot - pd.Timedelta("30min")]]
            x["countback"] = (x["soc_end"] >= 97).sum() - (x["soc_end"] >= 97).cumsum()
            x = x[x["countback"] == 0]
            x = x[x["forced"] < (self.inverter.charger_power)]
            x = x[x["soc_end"] <= 97]
        return x

    def _high_cost_swaps(self, log=True):
        # --------------------------------------------------------------------------------------------
        #  Charging 1st Pass
        # --------------------------------------------------------------------------------------------

        if log and (self.host.debug and "C" in self.host.debug_cat):
            self.log(
                "SPR = Slot Power Required, SCPA = Slot Charger Power Available, SAC = Slot Available Capacity, RSC = Remaining Slot Capacity"
            )
            self.log("")

        done = False
        i = 0
        slots = []
        available = pd.Series(index=self.flows.index, data=(self.flows["forced"] == 0))
        tested = pd.Series(index=self.flows.index, data=False)
        slot_count = [0]
        best_cost = self.base_cost

        while not done:
            i += 1

            if (i > 96) or (available.sum() == 0):
                done = True

            import_cost = ((self.flows["import"] * self.flows["grid"]).clip(0) * self.flows["dt_hours"] / 1000)[
                ~tested
            ]

            if len(import_cost[self.flows["forced"] == 0]) > 0:
                max_import_cost = import_cost[self.flows["forced"] == 0].max()
                if len(import_cost[import_cost == max_import_cost]) > 0:
                    max_slot = import_cost[import_cost == max_import_cost].index[0]
                    max_slot_energy = round(
                        self.flows["grid"].loc[max_slot] / 1000 * self.flows["dt_hours"].loc[max_slot], 2
                    )  # kWh
                    str_log = f"{i:3d} {available.sum():3d} {max_slot.tz_convert(self.tz).strftime(TIME_FORMAT)}:"

                    if max_slot_energy > 0:
                        round_trip_energy_required = (
                            max_slot_energy / self.inverter.charger_efficiency / self.inverter.inverter_efficiency
                        )

                        search_window = self._search_window(self.flows, available, max_slot)
                        str_log += f" {round_trip_energy_required:5.2f} kWh at {max_import_cost:6.2f}p. "

                        if len(search_window) > 0:
                            min_price = search_window["import"].min()

                            window = search_window[search_window["import"] == min_price].index
                            start_window = window[0]
                            end_window = window[-1]

                            cost_at_min_price = round_trip_energy_required * min_price

                            str_log += f"<==> {start_window.tz_convert(self.tz).strftime(TIME_FORMAT)}: {min_price:5.2f}p/kWh {cost_at_min_price:5.2f}p "
                            str_log += f" SOC: {search_window.loc[window[0]]['soc']:5.1f}%->{search_window.loc[window[-1]]['soc_end']:5.1f}% "

                            slot_power_required = (
                                round_trip_energy_required * 1000 / search_window["dt_hours"].loc[window].sum()
                            )


                            # If the charge rate is really low, just use the last 2 slots to charge instead of all of the cheap slots
                            # Note, will only invoke for cheap rates that last for 3.5 hours or more. (Go, IOG, Eco7)

                            tolerance = self.host.get_config("forced_power_group_tolerance")
                            window_hours = search_window["dt_hours"].loc[window].sum()

                            # Energy already committed to this window by earlier swaps, plus what this swap
                            # would add, spread evenly across the whole window - not just this swap's own
                            # marginal slice.

                            existing_energy_wh = (
                                search_window["forced"].loc[window] * search_window["dt_hours"].loc[window]
                            ).sum()
                            projected_avg_power = (
                                existing_energy_wh + round_trip_energy_required * 1000
                            ) / window_hours

                            if projected_avg_power < (tolerance / 2) and window_hours > 3.5:
                                window = window[-2:]
                                slot_power_required = (
                                    round_trip_energy_required * 1000 / search_window["dt_hours"].loc[window].sum()
                                )
                                start_window = window[0]
                                end_window = window[-1]


                            if round(cost_at_min_price, 1) < round(max_import_cost, 1):
                                slots_added = 0
                                j = 1
                                for slot in window:
                                    slot_charger_power_available = max(
                                        self.inverter.charger_power
                                        - search_window["forced"].loc[slot],
                                    #     - search_window["solar"].loc[slot],  # certain this isnt required. Forced is what the battery charges at, independent of solar
                                        0,
                                    )
                                    slot_available_capacity = max(
                                        ((100 - search_window["soc_end"].loc[slot]) / 100 * self.battery.capacity)
                                        / search_window["dt_hours"].loc[slot],
                                        0,
                                    )
                                    min_power = min(
                                        slot_power_required,
                                        slot_charger_power_available,
                                        slot_available_capacity,
                                    )
                                    remaining_slot_capacity = slot_charger_power_available - min_power

                                    if remaining_slot_capacity < 10:
                                        available[slot] = False

                                    if log and self.host.debug:
                                        # if log:
                                        str_log_x = (
                                            # f">>> {i:3d} Slot: {slot.strftime(TIME_FORMAT)} Factor: {factor:0.3f} Forced: {search_window['forced'].loc[slot]:6.0f}W  "
                                            f">>> {i:3d} Slot: {slot.strftime(TIME_FORMAT)} Forced: {search_window['forced'].loc[slot]:6.0f}W  "
                                            + f"End SOC: {search_window['soc_end'].loc[slot]:4.1f}%  SPR: {slot_power_required:6.0f}W  "
                                            + f"SCPA: {slot_charger_power_available:6.0f}W  SAC: {slot_available_capacity:6.0f}W  Min Power: {min_power:6.0f}W "
                                            + f"RSC: {remaining_slot_capacity:6.0f}W"
                                        )
                                        if not available[slot]:
                                            str_log_x += " <== FULL"
                                        self.log(str_log_x)

                                    slots.append(
                                        (
                                            slot,
                                            round(min_power, 0),
                                        )
                                    )
                                    slots_added += 1

                                self.calculate_flows(slots=slots)
                                self.net_costs.append(self.net_cost)

                                slot_count.append(len(window))

                                str_log += f"New SOC: {self.flows.loc[start_window]['soc']:5.1f}%->{self.flows.loc[end_window]['soc_end']:5.1f}% "
                                best_cost = self.net_costs[-1]
                                str_log += f"Net: {best_cost:6.1f}"

                                if log:
                                    self.log(str_log)

                            else:
                                if log:
                                    self.log(str_log + "No cheaper slots")
                                tested.loc[max_slot] = True
                        else:
                            if log:
                                self.log(str_log + "No search window")
                            tested.loc[max_slot] = True
                else:
                    done = True
            else:
                self.log("No slots available")
                done = True

        self.calculate_flows(slots=slots)
        self.best_cost = self.net_cost

        if self.base_cost - best_cost <= self.host.get_config("pass_threshold_p"):
            if log:
                self.log(
                    f"Charge net cost delta:  {self.base_cost - best_cost:0.1f}p: < Pass Threshold ({self.host.get_config('pass_threshold_p'):0.1f}p) => Slots Excluded"
                )
            slots = []
            self.best_cost = self.base_cost
            self.calculate_flows()

        self.slots = slots

    def _low_cost_charging(self, log=True, test=True):
        """
        test: If True: test the slots agains the thresholds and save the slots to self._slots
              If False: don't test the slots, just calculate them and retuen the resulting slots array

        """
        slots = [slot for slot in self.slots]
        best_cost = self.best_cost
        slots_added = 0

        # Check how many slots which aren't full are at an import price less than any export price:
        max_export_price = self.flows[self.flows["forced"] <= 0]["export"].max()
        if log:
            self.log("")
            self.log("Low Cost Charging")
            self.log("------------------")
            self.log("")

        # net_cost_previous = best_cost

        if log:
            self.log(f"Max export price when there is no forced charge: {max_export_price:0.2f}p/kWh.")

        i = 0
        available = (
            (self.flows["import"] < max_export_price)
            & (self.flows["forced"] < self.inverter.charger_power)
            & (self.flows["forced"] >= 0)
        )

        a0 = available.sum()
        if log:
            self.log(f"{available.sum()} slots have an import price less than the max export price")
        done = available.sum() == 0

        if self.host.debug and "C" in self.host.debug_cat:
            self.log("Self.flows is")
            self.log(f"\n{self.flows.to_string()}")
            self.log("")
            self.log(f"best_cost = {best_cost}")
            self.log("")

        while not done:
            x = (
                self.flows.loc[available]
                .loc[self.flows["import"] < max_export_price]
                .loc[self.flows["forced"] < self.inverter.charger_power]
                .loc[self.flows["forced"] >= 0]
                .copy()
            )
            i += 1
            done = i > a0

            min_price = x["import"].min()

            # Add rounding to ensure matching (may not be needed)
            x["import"] = x["import"].round(2)
            min_price = np.round(min_price, 2)

            if len(x[x["import"] == min_price]) > 0:
                start_window = x[x["import"] == min_price].index[0]
                available.loc[start_window] = False
                str_log = ""
                str_log = f"{available.sum():>2d} Min import price {min_price:5.2f}p/kWh at {start_window.strftime(TIME_FORMAT)} {x.loc[start_window]['forced']:4.0f}W "

                str_log += "  "

                str_log += f"SOC: {x.loc[start_window]['soc']:5.1f}%->{x.loc[start_window]['soc_end']:5.1f}% "

                if self.host.debug and "C" in self.host.debug_cat:
                    self.log(
                        f"SOC (before modelling Forced Charge): {x.loc[start_window]['soc']:5.1f}%->{x.loc[start_window]['soc_end']:5.1f}% "
                    )

                forced_charge = min(
                    min(self.battery.max_charge_power, self.inverter.charger_power)
                    - x["forced"].loc[start_window]
                    - x["solar"].loc[start_window],
                    ((100 - x["soc_end"].loc[start_window]) / 100 * self.battery.capacity)
                    / x["dt_hours"].loc[start_window],
                )

                if self.host.debug and "C" in self.host.debug_cat:
                    value1 = (
                        min(self.battery.max_charge_power, self.inverter.charger_power)
                        - x["forced"].loc[start_window]
                        - x["solar"].loc[start_window]
                    )
                    value2 = (100 - x["soc_end"].loc[start_window]) / 100 * self.battery.capacity
                    value3 = x["dt_hours"].loc[start_window]
                    value4 = ((100 - x["soc_end"].loc[start_window]) / 100 * self.battery.capacity) / x[
                        "dt_hours"
                    ].loc[start_window]
                    self.log(f"Start window = {start_window}")
                    self.log(
                        f"Value 1 = {value1:6.1f}, Value2 = {value2:6.1f}, Value3 = {value3:6.1f}, Value4 = {value4:6.1f}"
                    )
                    self.log(f"Forced Charge = {forced_charge}")
                slot = (
                    start_window,
                    forced_charge,
                )

                slots.append(slot)

                self.calculate_flows(slots=slots)

                if test:
                    if self.host.debug and "F" in self.host.debug_cat:
                        self.log("self.flows after flows called = ")
                        self.log(f"\n{self.flows.to_string()}")

                    net_cost = self.net_cost

                    if self.host.debug and "C" in self.host.debug_cat:
                        self.log(f"Cost = {net_cost:5.1f}")
                        if net_cost < best_cost:
                            self.log("Cost reduction found - printing flows")
                            self.log(f"\n{self.flows.to_string()}")

                    str_log += f"Net: {net_cost:5.1f} "
                    if net_cost < best_cost - self.host.get_config("slot_threshold_p"):
                        str_log += f"New SOC: {self.flows.loc[start_window]['soc']:5.1f}%->{self.flows.loc[start_window]['soc_end']:5.1f}% "
                        str_log += f"Max export: {-self.flows['grid'].min():0.0f}W "
                        best_cost = net_cost
                        slots_added += 1
                        if log:
                            self.log(str_log)
                    else:
                        # We aren't using this slot so take it out of slots and new_slots, and add it to unused_slots
                        slots = slots[:-1]
                        self.calculate_flows(slots=slots)

                done = available.sum() == 0
            else:
                done = True

        if test:
            cost_delta = best_cost - self.best_cost
            str_log = f"Charge net cost delta:{(-cost_delta):5.1f}p"
            if cost_delta >= -self.host.get_config("pass_threshold_p"):
                self.slots_added = 0
                str_log += f": < Pass Threshold {self.host.get_config('pass_threshold_p'):0.1f}p => Slots Excluded"
                self.calculate_flows(slots=self.slots)
            else:
                str_log += f": > Pass Threshold {self.host.get_config('pass_threshold_p'):0.1f}p => Slots Included"
                # Revert to the original slots and put all the new_slots into unuseded slots, ahead of the ones that failed the slot threshold test
                self.slots = slots
                self.slots_added = slots_added
                self.best_cost = best_cost

            if log:
                self.log("")
                self.log(str_log)
                self._log_slots()
        else:
            return slots


    def _charge_to_100(self, log=True):
        """If charge_to_100 is enabled, top up the battery evenly across all
        cheap-rate slots so that SOC at the end of the cheap window reaches 100%.
        Unlike _low_cost_charging this is not cost-gated: the whole point is to
        accept the (usually tiny) extra cost in exchange for a full battery.

        This is intended for import-only tariffs (e.g. Octopus Go) where there is no
        export revenue to justify arbitrage. The optimiser will otherwise leave the
        battery deliberately low just before the cheap window to minimise cost, which
        is unhelpful in winter when consumption is unpredictable.

        For users with an export tariff, Fill First is the correct alternative - it
        works within the discharge optimiser and is aware of arbitrage value.

        Not compatible with: forced_discharge, fill_first, or variable-rate tariffs
        such as Octopus Agile where no distinct cheap window exists.
        """

        if not self.host.get_config("charge_to_100"):
            return

        if self.host.get_config("forced_discharge"):
            if log:
                self.log("")
                self.log("Charge to 100%")
                self.log("--------------")
                self.log("")
                self.log(
                    "Charge to 100% skipped: forced discharge is enabled. "
                    "Use Fill First for optimised overnight charging when discharge is active."
                )
            return

        if log:
            self.log("")
            self.log("Charge to 100%")
            self.log("--------------")
            self.log("")

        # Identify the cheap-rate window: a contiguous block of slots at the
        # minimum import price that is long enough to represent a genuine overnight
        # cheap period (not an isolated Agile bargain slot).
        MIN_CHEAP_WINDOW_MINUTES = 150

        min_import_price = self.flows["import"].min()
        median_import_price = self.flows["import"].median()

        # Guard 1: cheap rate must be meaningfully below the median (rules out Agile
        # where the "cheapest" slot is only marginally cheaper than the rest).
        if median_import_price > 0 and min_import_price >= 0.5 * median_import_price:
            if log:
                self.log(
                    f"Charge to 100% skipped: min import price ({min_import_price:.2f}p/kWh) is not "
                    f"sufficiently below median ({median_import_price:.2f}p/kWh) - tariff does not "
                    f"appear to have a distinct cheap-rate window (e.g. Agile)."
                )
            return

        cheap_mask = self.flows["import"] == min_import_price

        # Guard 2: the contiguous cheap block must be long enough to be a real window.
        # Find the largest contiguous run of cheap slots and use that as the window.
        cheap_groups = cheap_mask.ne(cheap_mask.shift()).cumsum()
        largest_group = (
            cheap_mask[cheap_mask]
            .groupby(cheap_groups[cheap_mask])
            .apply(lambda g: g.index)
        )
        window_durations = {
            grp: (idx[-1] - idx[0] + self.flows["dt_hours"].loc[idx[0]] * pd.Timedelta("1h"))
            for grp, idx in largest_group.items()
        }
        # Cheap blocks long enough to be a genuine window (rules out isolated Agile / IOG dispatch slots)
        min_window = pd.Timedelta(minutes=MIN_CHEAP_WINDOW_MINUTES)
        genuine = [g for g, d in window_durations.items() if d >= min_window]

        if not genuine:
            if log:
                self.log(
                    f"Charge to 100% skipped: no contiguous cheap-rate block of at least "
                    f"{MIN_CHEAP_WINDOW_MINUTES} min in the horizon. "
                    f"Enable this feature only with a tariff that has a fixed cheap window(s) e.g. Cosy, Go, Flux, IOG."
                )
            return

        # The next window is the earliest genuine block. A window already under way may have
        # less than the minimum left, so also accept the block that starts at the current slot
        # if the time of day falls inside the daily span of a genuine window.
        first_slot = self.flows.index[0]
        now_min = first_slot.hour * 60 + first_slot.minute
        spans = [
            (largest_group[g][0].hour * 60 + largest_group[g][0].minute, window_durations[g].total_seconds() / 60)
            for g in genuine
        ]
        in_progress = [
            g for g, idx in largest_group.items()
            if idx[0] == first_slot and any((now_min - start) % 1440 < length for start, length in spans)
        ]
        next_window = min(set(genuine) | set(in_progress), key=lambda g: largest_group[g][0])

        # Charge to 100% within the next cheap window only.
        cheap_window_index = largest_group[next_window]
        cheap_mask = self.flows.index.isin(cheap_window_index)
        cheap_slots = self.flows[cheap_mask]

        if cheap_slots.empty:
            if log:
                self.log("No cheap-rate slots found - skipping.")
            return

        # What SOC does the optimiser leave us with at the end of the cheap window?
        soc_start_of_window = cheap_slots["soc"].iloc[0]
        deficit_pct = 100.0 - soc_start_of_window

        if log:
            self.log(
                f"Cheap-rate window: {cheap_slots.index[0].strftime(TIME_FORMAT)} - "
                f"{cheap_slots.index[-1].strftime(TIME_FORMAT)}  "
                f"({len(cheap_slots)} slots @ {min_import_price:.2f}p/kWh)"
            )
            self.log(f"SOC at start of cheap window: {soc_start_of_window:.1f}%  Deficit: {deficit_pct:.1f}%")

        if deficit_pct <= 0:
            if log:
                self.log("Battery already at 100% at end of cheap window - nothing to do.")
            return

        # Energy needed to fill from current plan end-SOC to 100% (Wh, at the battery terminals).
        # We account for charger efficiency: more grid energy is needed than battery energy stored.
        energy_deficit_wh = (deficit_pct / 100.0) * self.battery.capacity

        # How much extra power can each cheap slot absorb?  Cap at (charger_power - solar - existing forced).
        max_charger = min(self.battery.max_charge_power, self.inverter.charger_power)
        cheap_headroom = (
            max_charger
            - cheap_slots["forced"]
            - cheap_slots["solar"]
        ).clip(lower=0)

        total_headroom_wh = (cheap_headroom * cheap_slots["dt_hours"]).sum()

        if total_headroom_wh <= 0:
            if log:
                self.log("WARNING: No headroom in cheap-rate slots - cannot add charge.")
            return

        if log:
            self.log(f"Energy deficit: {energy_deficit_wh:.0f} Wh  Total headroom: {total_headroom_wh:.0f} Wh")

        if total_headroom_wh < energy_deficit_wh:
            shortfall_pct = ((energy_deficit_wh - total_headroom_wh) / self.battery.capacity) * 100
            if log:
                self.log(
                    f"WARNING: Cheap-rate window has insufficient headroom to reach 100%. "
                    f"Maximum achievable SOC is approximately "
                    f"{soc_start_of_window + (total_headroom_wh / self.battery.capacity * 100):.1f}% "
                    f"({shortfall_pct:.1f}% short). Consider a longer charge window or higher charger power."
                )

        # Distribute the deficit evenly (in power terms) across all cheap slots,
        # capped per slot by its individual headroom.

        # Distribute charge iteratively across cheap slots, recalculating after each
        # slot addition so that consumption within the window is naturally accounted for.
        # At each step, spread the remaining deficit evenly across remaining slot-hours.

        slots = [slot for slot in self.slots]
        total_slot_hours = cheap_slots["dt_hours"].sum()
        flat_power = (energy_deficit_wh / self.inverter.charger_efficiency) / total_slot_hours

        for t in cheap_slots.index:
            headroom = float(cheap_headroom.loc[t])
            if headroom <= 0:
                continue
            added_power = min(flat_power, headroom)
            if added_power > 0:
                slots.append((t, added_power))

        self.calculate_flows(slots=slots)

        soc_end_new = self.flows[cheap_mask]["soc_end"].iloc[-1]

        if soc_end_new < 99.5:
            shortfall_pct = 100.0 - soc_end_new
            if log:
                self.log(
                    f"WARNING: Cheap-rate window has insufficient headroom to reach 100%. "
                    f"Maximum achievable SOC is approximately {soc_end_new:.1f}% "
                    f"({shortfall_pct:.1f}% short). Consider a longer charge window or higher charger power."
                )

        cost_delta = self.net_cost - self.best_cost

        if log:
            self.log(
                f"New SOC at end of cheap window: {soc_end_new:.1f}%  "
                f"Cost delta: +{cost_delta:.1f}p"
            )


        self.slots = slots
        self.best_cost = self.net_cost

        if log:
            self.log("Charge to 100% slots accepted.")

  
    def _discharging(self, log=True, fill_first=False):
        # -----------
        # Discharging
        # -----------
        if log:
            self.log("")
            str_log = "Forced Discharging"
            if fill_first:
                str_log += "(Fill First)"
            self.log(str_log)
            self.log("-" * len(str_log))
            self.log("")

        slots = [slot for slot in self.slots]
        best_cost = self.best_cost
        slots_added = self.slots_added

        if fill_first:
            # If we are filling first, we first need to find all the slots we could use for filling
            # We need to do this iteratively using the same logic as in low cost charging

            slot_length = len(slots)
            slots = self._low_cost_charging(log=False, test=False)
            charging_slots_added = len(slots) - slot_length
            self.calculate_flows(slots=slots)
            best_cost = self.net_cost
            if log:
                self.log(f"Added {charging_slots_added} charging slots. Best cost with charging = {best_cost:6.1f}p")

            if log:
                self._log_slots(slots=slots)
            slots_added += charging_slots_added

        # Check how many slots which aren't full are at an export price less than any import price:
        min_import_price = self.flows["import"].min()

        i = 0
        available = (self.flows["export"] > min_import_price) & (self.flows["forced"] == 0)
        a0 = available.sum()
        if log:
            self.log(f"{available.sum()} slots have an export price greater than the min import price")
        done = available.sum() == 0

        while not done:
            x = self.flows[available].copy()
            i += 1
            done = i > a0
            max_price = x["export"].max()

            if len(x[x["export"] == max_price]) > 0:
                # self.log("Entered routine successfully")
                start_window = x[x["export"] == max_price].index[-1]  # Start from the last
                available.loc[start_window] = False
                str_log = f"{available.sum():>2d} Max export price {max_price:5.2f}p/kWh at {start_window.strftime(TIME_FORMAT)} "
                str_log += "  "

                str_log += f"SOC: {x.loc[start_window]['soc']:5.1f}%->{x.loc[start_window]['soc_end']:5.1f}% "

                slot = (
                    start_window,
                    -min(
                        self.battery.max_discharge_power,
                        ((x["soc_end"].loc[start_window] - self.battery.max_dod) / 100 * self.battery.capacity)
                        / x["dt_hours"].loc[start_window],
                    ),
                )
                slots.append(slot)

                self.calculate_flows(slots=slots)

                if self.host.debug and "F" in self.host.debug_cat:
                    self.log("self.flows after flows called = ")
                    self.log(f"\n{self.flows.to_string()}")

                net_cost = self.net_cost

                str_log += f"Net: {net_cost:5.1f} "
                str_log += f"New SOC: {self.flows.loc[start_window]['soc']:5.1f}%->{self.flows.loc[start_window]['soc_end']:5.1f}% "
                str_log += f"Max export: {-self.flows['grid'].min():0.0f}W "
                if net_cost < best_cost - self.host.get_config("slot_threshold_p"):
                    if log:
                        self.log(str_log)
                    best_cost = net_cost
                    slots_added += 1

                else:
                    # done = True
                    slots = slots[:-1]
                    self.calculate_flows(slots=slots)

            else:
                done = True

        cost_delta = best_cost - self.best_cost
        str_log = f"Discharge net cost delta:{(-cost_delta):5.1f}p"
        if cost_delta > -self.host.get_config("discharge_threshold_p"):
            str_log += (
                f": < Discharge threshold ({self.host.get_config('discharge_threshold_p'):0.1f}p) => Slots excluded"
            )
        else:
            str_log += (
                f": > Discharge Threshold ({self.host.get_config('discharge_threshold_p'):0.1f}p) => Slots included"
            )
            self.slots = slots
            self.slots_added = slots_added
            self.best_cost = best_cost

        if log:
            self.log("")
            self.log(str_log)
            self._log_slots()

    def _log_slots(self, slots=None):
        if slots is None:
            slots = self.slots

        if len(slots) > 0:
            df = pd.DataFrame(self.slots).set_axis(["Start", "Power"], axis=1)
            df = df.set_index("Start")
            df = df.groupby(level=0).sum()
            self.log("")

            if self.host.debug and "C" in self.host.debug_cat:
                self.log(f"Interim Slot Summary:\n{df.to_string()}")


# %%