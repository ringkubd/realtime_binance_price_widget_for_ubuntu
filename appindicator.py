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
        self.coins = sorted(self._load_coins(), key=lambda x: x["symbol"])
        self.price_items = {}
        self.latest_prices = {}
        self.websockets = {"spot": None, "futures": None}
        self.ws_tasks = {"spot": None, "futures": None}

        # Create indicator with no icon (text only)
        self.indicator = AppIndicator3.Indicator.new(
            "binance-indicator",
            "dialog-information",  # Minimal theme icon
            AppIndicator3.IndicatorCategory.APPLICATION_STATUS,
        )
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_icon_theme_path("")  # No custom icons

        self._build_menu()

        # Start asyncio integration
        self._ws_started = False
        GLib.timeout_add(100, self._asyncio_integration)

    def _asyncio_integration(self):
        try:
            loop = asyncio.get_event_loop()
            if not self._ws_started:
                # Start both spot and futures WebSocket connections
                self.ws_tasks["spot"] = loop.create_task(self.listen_prices("spot"))
                self.ws_tasks["futures"] = loop.create_task(
                    self.listen_prices("futures")
                )
                self._ws_started = True
            loop.stop()
            loop.run_forever()
        except Exception as e:
            print(f"Asyncio integration error: {e}")
        return True

    def _build_menu(self):
        self.menu = Gtk.Menu()

        # Add coin items
        for coin in self.coins:
            self._add_coin_menu_item(coin["symbol"], coin["market_type"])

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

    def _add_coin_menu_item(self, symbol, market_type):
        # Create submenu for each coin
        display_symbol = symbol.upper().replace("USDT", "")
        market_label = f" ({market_type.upper()})" if market_type == "futures" else ""
        coin_item = Gtk.MenuItem(label=f"{display_symbol}{market_label}: Loading...")
        submenu = Gtk.Menu()

        # Enable/Disable toggle
        toggle_item = Gtk.CheckMenuItem(label="Enable Price Updates")
        toggle_item.set_active(True)
        toggle_item.connect("toggled", self.on_toggle_coin, symbol, market_type)
        toggle_item.show()
        submenu.append(toggle_item)

        # Delete option
        delete_item = Gtk.MenuItem(label="Remove Coin")
        delete_item.connect("activate", self.on_delete_coin, symbol, market_type)
        delete_item.show()
        submenu.append(delete_item)

        coin_item.set_submenu(submenu)
        coin_item.show()
        self.menu.append(coin_item)

        # Store references with market type
        key = f"{symbol.lower()}_{market_type}"
        self.price_items[key] = {
            "item": coin_item,
            "toggle": toggle_item,
            "enabled": True,
            "symbol": symbol,
            "market_type": market_type,
        }

    def on_toggle_coin(self, menu_item, symbol, market_type):
        active = menu_item.get_active()
        key = f"{symbol.lower()}_{market_type}"
        if key in self.price_items:
            self.price_items[key]["enabled"] = active
        print(
            f"Coin {symbol} ({market_type}) updates: {'enabled' if active else 'disabled'}"
        )

    def on_delete_coin(self, menu_item, symbol, market_type):
        # Confirm deletion
        dialog = Gtk.MessageDialog(
            transient_for=None,
            flags=0,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.YES_NO,
            text=f"Remove {symbol.upper()} ({market_type}) from the list?",
        )
        response = dialog.run()
        dialog.destroy()

        if response == Gtk.ResponseType.YES:
            self.remove_coin(symbol, market_type)
            self._refresh_menu()
            self._restart_websockets()

    def on_add_pair(self, menuitem):
        dialog = Gtk.Dialog(title="Add New Pair", transient_for=None, flags=0)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Add", Gtk.ResponseType.OK)
        dialog.set_default_size(300, 200)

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

        # Market type selection
        market_label = Gtk.Label(label="Market type:")
        box.add(market_label)

        market_combo = Gtk.ComboBoxText()
        market_combo.append("spot", "Spot")
        market_combo.append("futures", "Futures")
        market_combo.set_active(0)  # Default to spot
        box.add(market_combo)

        info_label = Gtk.Label()
        info_label.set_markup(
            "<small>Choose 'Futures' for perpetual contracts like MYXUSDT</small>"
        )
        box.add(info_label)

        dialog.show_all()
        response = dialog.run()

        if response == Gtk.ResponseType.OK:
            symbol = entry.get_text().strip().lower()
            market_type = market_combo.get_active_id()
            if symbol and not self._coin_exists(symbol, market_type):
                self.add_coin(symbol, market_type)
                self._refresh_menu()
                self._restart_websockets()

        dialog.destroy()

    def _coin_exists(self, symbol, market_type):
        return any(
            coin["symbol"] == symbol and coin["market_type"] == market_type
            for coin in self.coins
        )

    def _refresh_menu(self):
        # Clear menu
        for child in self.menu.get_children():
            self.menu.remove(child)

        # Reload coins and rebuild
        self.coins = sorted(self._load_coins(), key=lambda x: x["symbol"])
        self.price_items.clear()
        self._build_menu()

    def _restart_websockets(self):
        # Cancel existing websocket tasks
        for market_type, task in self.ws_tasks.items():
            if task and not task.done():
                task.cancel()

        # Start new websocket connections
        loop = asyncio.get_event_loop()
        self.ws_tasks["spot"] = loop.create_task(self.listen_prices("spot"))
        self.ws_tasks["futures"] = loop.create_task(self.listen_prices("futures"))

    async def listen_prices(self, market_type):
        # Get coins for this market type
        coins_for_market = [
            coin["symbol"] for coin in self.coins if coin["market_type"] == market_type
        ]

        if not coins_for_market:
            print(f"No coins found for {market_type} market")
            return

        stream = "/".join([f"{s}@trade" for s in coins_for_market])

        # Different URLs for spot and futures
        if market_type == "spot":
            url = f"wss://stream.binance.com:9443/stream?streams={stream}"
        else:  # futures
            url = f"wss://fstream.binance.com/stream?streams={stream}"

        while True:  # Reconnection loop
            try:
                print(f"Connecting to {market_type}: {url}")
                async with websockets.connect(url) as websocket:
                    self.websockets[market_type] = websocket
                    print(f"Connected successfully to {market_type} market")
                    async for message in websocket:
                        try:
                            data = json.loads(message)
                            if "stream" in data and "data" in data:
                                symbol = data["stream"].split("@")[0]
                                price = float(data["data"]["p"])
                                print(
                                    f"Price update ({market_type}): {symbol} = ${price:.4f}"
                                )
                                GLib.idle_add(
                                    self.update_price, symbol, price, market_type
                                )
                        except (KeyError, ValueError, TypeError) as e:
                            print(f"Error parsing {market_type} message: {e}")
                            continue
            except Exception as e:
                print(f"{market_type} connection failed: {e}")
                print(f"Retrying {market_type} connection in 5 seconds...")
                await asyncio.sleep(5)

    def update_price(self, symbol, price, market_type):
        key = f"{symbol.lower()}_{market_type}"

        # Update individual menu item if enabled
        if key in self.price_items and self.price_items[key]["enabled"]:
            item = self.price_items[key]["item"]
            # Remove USDT from display
            display_symbol = symbol.upper().replace("USDT", "")
            market_label = (
                f" ({market_type.upper()})" if market_type == "futures" else ""
            )
            item.set_label(f"{display_symbol}{market_label}: ${price:.4f}")

            # Store latest price with market type
            self.latest_prices[key] = {
                "price": price,
                "symbol": symbol,
                "market_type": market_type,
            }

            # Update indicator label with active prices
            self._update_indicator_label()

    def _update_indicator_label(self):
        # Show prices of enabled coins in the tray (compact format)
        active_prices = []
        for key, price_data in self.latest_prices.items():
            if key in self.price_items and self.price_items[key]["enabled"]:
                price = price_data["price"]
                symbol = price_data["symbol"]
                market_type = price_data["market_type"]

                # Remove USDT and make compact
                display_symbol = symbol.upper().replace("USDT", "")
                # Add market indicator for futures
                # if market_type == "futures":
                #     display_symbol += "F"

                # Use shorter format for space efficiency
                if price >= 1:
                    price_str = f"{price:.3f}"
                else:
                    price_str = f"{price:.6f}"
                active_prices.append(f"{display_symbol}{price_str}")

        # Limit to 4 coins and use compact separator
        label = " ".join(active_prices[:4])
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
                symbol TEXT NOT NULL,
                market_type TEXT DEFAULT 'spot',
                enabled INTEGER DEFAULT 1,
                UNIQUE(symbol, market_type)
            )
        """)

        # Check if we need to migrate existing data
        c.execute("PRAGMA table_info(coins)")
        columns = [column[1] for column in c.fetchall()]
        if "market_type" not in columns:
            # Add market_type column to existing table
            c.execute("ALTER TABLE coins ADD COLUMN market_type TEXT DEFAULT 'spot'")

        # Insert default coins if table is empty
        c.execute("SELECT COUNT(*) FROM coins")
        if c.fetchone()[0] == 0:
            default_coins = [
                ("btcusdt", "spot"),
                ("ethusdt", "spot"),
                ("adausdt", "spot"),
                ("myxusdt", "futures"),  # This coin only exists on futures
            ]
            c.executemany(
                "INSERT INTO coins (symbol, market_type) VALUES (?, ?)", default_coins
            )

        conn.commit()
        conn.close()

    def _load_coins(self):
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute("SELECT symbol, market_type FROM coins ORDER BY symbol")
        coins = []
        for row in c.fetchall():
            symbol, market_type = row
            coins.append({"symbol": symbol, "market_type": market_type or "spot"})
        conn.close()
        return coins

    def add_coin(self, symbol, market_type="spot"):
        symbol = symbol.lower()
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        try:
            c.execute(
                "INSERT INTO coins (symbol, market_type) VALUES (?, ?)",
                (symbol, market_type),
            )
            conn.commit()
            print(f"Added coin: {symbol} ({market_type})")
        except sqlite3.IntegrityError:
            print(f"Coin {symbol} ({market_type}) already exists")
        conn.close()

    def remove_coin(self, symbol, market_type):
        symbol = symbol.lower()
        conn = sqlite3.connect(self.db_path)
        c = conn.cursor()
        c.execute(
            "DELETE FROM coins WHERE symbol = ? AND market_type = ?",
            (symbol, market_type),
        )
        conn.commit()
        conn.close()
        print(f"Removed coin: {symbol} ({market_type})")

    def quit(self, _):
        # Cancel websocket tasks
        for market_type, task in self.ws_tasks.items():
            if task and not task.done():
                task.cancel()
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
