import signal
import sys
import os
import asyncio
import json
import gi
import websockets
import sqlite3

# Ensure SelectorEventLoop is used on Linux for GLib integration (Ubuntu 24+)
if sys.platform.startswith("linux"):
    try:
        asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
    except ImportError:
        pass

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")

from gi.repository import Gtk, GLib, AyatanaAppIndicator3 as AppIndicator3


class BinanceTrayApp:
    def __init__(self):
        self.db_path = os.path.join(os.path.dirname(__file__), "coins.db")
        self._init_db()
        self.symbols = sorted(self._load_coins())
        self.price_items = {}
        self.latest_prices = {}
        self.websocket = None
        self.ws_task = None

        # Create indicator with theme icon
        self.indicator = AppIndicator3.Indicator.new(
            "binance-indicator",
            "indicator-messages",
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)

        self._build_menu()

        # Start asyncio integration
        self._ws_started = False
        GLib.timeout_add(100, self._asyncio_integration)

    def _asyncio_integration(self):
        try:
            loop = asyncio.get_event_loop()
            if not self._ws_started:
                self.ws_task = loop.create_task(self.listen_prices())
                self._ws_started = True
            loop.stop()
            loop.run_forever()
        except Exception as e:
            print(f"Asyncio integration error: {e}")
        return True

    def _build_menu(self):
        self.menu = Gtk.Menu()

        # Add coin items
        for symbol in self.symbols:
            self._add_coin_menu_item(symbol)

        # Separator
        separator = Gtk.SeparatorMenuItem()
        separator.show()
        self.menu.append(separator)

        # Add New Pair
        add_item = Gtk.MenuItem(label="Add New Pair")
        add_item.connect("activate", self.on_add_pair)
        add_item.show()
        self.menu.append(add_item)

        # Quit
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", self.quit)
        quit_item.show()
        self.menu.append(quit_item)

        self.indicator.set_menu(self.menu)

    def _add_coin_menu_item(self, symbol):
        # Create submenu for each coin
        coin_item = Gtk.MenuItem(label=f"{symbol.upper()}: Loading...")
        submenu = Gtk.Menu()

        # Enable/Disable toggle
        toggle_item = Gtk.CheckMenuItem(label="Enable Price Updates")
        toggle_item.set_active(True)
        toggle_item.connect("toggled", self.on_toggle_coin, symbol)
        toggle_item.show()
        submenu.append(toggle_item)

        # Delete option
        delete_item = Gtk.MenuItem(label="Remove Coin")
        delete_item.connect("activate", self.on_delete_coin, symbol)
        delete_item.show()
        submenu.append(delete_item)

        coin_item.set_submenu(submenu)
        coin_item.show()
        self.menu.append(coin_item)

        # Store references
        self.price_items[symbol.lower()] = {
            "item": coin_item,
            "toggle": toggle_item,
            "enabled": True,
        }

    def on_toggle_coin(self, menu_item, symbol):
        active = menu_item.get_active()
        key = symbol.lower()
        if key in self.price_items:
            self.price_items[key]["enabled"] = active
        print(f"Coin {symbol} updates: {'enabled' if active else 'disabled'}")

    def on_delete_coin(self, menu_item, symbol):
        # Confirm deletion
        dialog = Gtk.MessageDialog(
            transient_for=None,
            flags=0,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=f"Remove {symbol.upper()} from the list?",
        )
        response = dialog.run()
        dialog.destroy()

        if response == Gtk.ResponseType.YES:
            self.remove_coin(symbol)
            self._refresh_menu()
            self._restart_websocket()

    def on_add_pair(self, menuitem):
        dialog = Gtk.Dialog(title="Add New Pair", transient_for=None, flags=0)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Add", Gtk.ResponseType.OK)
        dialog.set_default_size(300, 150)

        box = dialog.get_content_area()
        box.set_spacing(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_left(10)
        box.set_margin_right(10)

        label = Gtk.Label(label="Enter coin pair symbol:")
        box.add(label)

        entry = Gtk.Entry()
        entry.set_placeholder_text("e.g. btcusdt, ethusdt, adausdt")
        box.add(entry)

        info_label = Gtk.Label()
        info_label.set_markup("<small>Supports both spot and futures markets</small>")
        box.add(info_label)

        dialog.show_all()
        response = dialog.run()

        if response == Gtk.ResponseType.OK:
            symbol = entry.get_text().strip().lower()
            if symbol and symbol not in [s.lower() for s in self.symbols]:
                self.add_coin(symbol)
                self._refresh_menu()
                self._restart_websocket()

        dialog.destroy()

    def _refresh_menu(self):
        # Clear menu
        for child in self.menu.get_children():
            self.menu.remove(child)

        # Reload symbols and rebuild
        self.symbols = sorted(self._load_coins())
        self.price_items.clear()
        self._build_menu()

    def _restart_websocket(self):
        # Cancel existing websocket task
        if self.ws_task and not self.ws_task.done():
            self.ws_task.cancel()

        # Start new websocket connection
        loop = asyncio.get_event_loop()
        self.ws_task = loop.create_task(self.listen_prices())

    async def listen_prices(self):
        if not self.symbols:
            return

        stream = "/".join([f"{s}@trade" for s in self.symbols])

        # Try spot first, then futures
        urls = [
            f"wss://stream.binance.com:9443/stream?streams={stream}",
            f"wss://fstream.binance.com/stream?streams={stream}",
        ]

        for url in urls:
            try:
                print(f"Connecting to: {url}")
                async with websockets.connect(url) as websocket:
                    self.websocket = websocket
                    async for message in websocket:
                        try:
                            data = json.loads(message)
                            symbol = data["stream"].split("@")[0]
                            price = float(data["data"]["p"])
                            GLib.idle_add(self.update_price, symbol, price)
                        except (KeyError, ValueError) as e:
                            print(f"Error parsing message: {e}")
                break
            except Exception as e:
                print(f"Connection failed: {e}")
                continue

    def update_price(self, symbol, price):
        key = symbol.lower()

        # Update individual menu item if enabled
        if key in self.price_items and self.price_items[key]["enabled"]:
            item = self.price_items[key]["item"]
            item.set_label(f"{symbol.upper()}: ${price:.2f}")

            # Store latest price
            self.latest_prices[key] = price

            # Update indicator label with active prices
            self._update_indicator_label()

    def _update_indicator_label(self):
        # Show prices of enabled coins in the tray
        active_prices = []
        for symbol in self.symbols:
            key = symbol.lower()
            if (
                key in self.price_items
                and self.price_items[key]["enabled"]
                and key in self.latest_prices
            ):
                price = self.latest_prices[key]
                active_prices.append(f"{symbol.upper()} ${price:.2f}")

        label = " | ".join(active_prices[:3])  # Limit to 3 coins to avoid overflow
        try:
            self.indicator.set_label(label, "")
        except Exception:
            pass

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS coins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT UNIQUE NOT NULL,
                enabled INTEGER DEFAULT 1
            )
        """)

        # Insert default coins if table is empty
        c.execute("SELECT COUNT(*) FROM coins")
        if c.fetchone()[0] == 0:
            default_coins = [("btcusdt",), ("ethusdt",), ("adausdt",)]
            c.executemany("INSERT INTO coins (symbol) VALUES (?)", default_coins)

        conn.commit()
        conn.close()

    def _load_coins(self):
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute("SELECT symbol FROM coins ORDER BY symbol")
        symbols = [row[0] for row in c.fetchall()]
        conn.close()
        return symbols

    def add_coin(self, symbol):
        symbol = symbol.lower()
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        try:
            c.execute("INSERT INTO coins (symbol) VALUES (?)", (symbol,))
            conn.commit()
            print(f"Added coin: {symbol}")
        except sqlite3.IntegrityError:
            print(f"Coin {symbol} already exists")
        conn.close()

    def remove_coin(self, symbol):
        symbol = symbol.lower()
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute("DELETE FROM coins WHERE symbol = ?", (symbol,))
        conn.commit()
        conn.close()
        print(f"Removed coin: {symbol}")

    def quit(self, _):
        # Cancel websocket task
        if self.ws_task and not self.ws_task.done():
            self.ws_task.cancel()
        Gtk.main_quit()


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    # Integrate asyncio event loop with GLib/GTK
    loop = asyncio.get_event_loop()
    try:
        GLib.io_add_watch(
            loop._csock.fileno(), GLib.IO_IN, lambda *a: loop._read_from_self() or True
        )
    except Exception as e:
        print(f"GLib.io_add_watch integration failed: {e}")

    BinanceTrayApp()
    Gtk.main()


if __name__ == "__main__":
    main()
