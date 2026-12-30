"""Uses data other than prices: buys a natural gas fund when it gets cold in New York.

gammatrade paper examples/weather.py --source alpaca --symbols UNG
"""

from gammatrade import Bar, DataEvent, Strategy
from gammatrade.data import DataSource, OpenMeteo


class ColdSpell(Strategy):
    cold = 0.0  # degrees Celsius
    mild = 8.0
    allocation = 0.5

    def on_start(self) -> None:
        self.temperature: float | None = None

    def data_sources(self) -> list[DataSource]:
        return [OpenMeteo(latitude=40.71, longitude=-74.01, interval=900)]

    def on_data(self, event: DataEvent) -> None:
        self.temperature = event.values["temperature_celsius"]

    def on_bar(self, bar: Bar) -> None:
        if self.temperature is None:
            return
        if self.temperature < self.cold and not self.position(bar.symbol).is_open:
            self.buy(bar.symbol, self.size(bar.symbol, self.allocation), trailing_stop=0.05)
        elif self.temperature > self.mild:
            self.close(bar.symbol)
