import json
import os
import re
import sqlite3
from contextlib import nullcontext
from pathlib import Path


MENU = json.loads(Path(__file__).with_name("menu.json").read_text(encoding="utf-8"))
PAGE_SIZE = 8
ASSETS = Path(__file__).with_name("menu-assets")


def money(amount):
    return f"₦{amount:,}"


class OrderChat:
    def __init__(self, database, customer=None):
        self.database = database
        self.customer = customer
        database.execute(
            "CREATE TABLE IF NOT EXISTS orders "
            "(id INTEGER PRIMARY KEY, details TEXT NOT NULL)"
        )
        self.reset()

    def reset(self):
        self.stage = "menu"
        self.items = []
        self.cart = {}
        self.fulfillment = ""
        self.address = ""
        self.customer_name = ""
        self.contact_phone = ""
        self.order_id = None
        self.selected_image = None
        self.response_image = None
        self.page_start = 0
        self.category = ""

    @staticmethod
    def menu_base_name(name):
        return re.sub(r"\s*\(₦[^)]*\)\s*$", "", name, flags=re.IGNORECASE).strip()

    def accept_website_order(self, message):
        lines = message.splitlines()
        values = {}
        item_lines = []
        in_items = False
        for line in lines[1:]:
            stripped = line.strip()
            if stripped.casefold() == "items:":
                in_items = True
                continue
            if in_items and stripped.casefold().startswith("website estimate"):
                in_items = False
                continue
            if in_items:
                if stripped:
                    item_lines.append(stripped)
                continue
            key, separator, value = stripped.partition(":")
            if separator:
                values[key.strip().casefold()] = value.strip()

        parsed = []
        for line in item_lines:
            match = re.fullmatch(r"(\d{1,2})\s*x\s*(.*?)\s*\|\|\s*unit_price=(\d{1,9})", line, flags=re.IGNORECASE)
            if not match:
                return "I couldn’t read one of the basket lines. Please type menu to order here, or ask staff for help."
            quantity = int(match.group(1))
            label = match.group(2).strip()
            website_price = int(match.group(3))
            if not label or quantity < 1 or quantity > 99:
                return "One basket item has an invalid name or quantity. Please review it and try again."
            base_label = label.split(" — ", 1)[0].strip()
            matches = []
            for category_items in MENU.values():
                for menu_item in category_items:
                    menu_name, menu_price = menu_item[0], menu_item[1]
                    if self.menu_base_name(menu_name).casefold() == base_label.casefold():
                        matches.append((menu_name, menu_price))
            exact_price = [candidate for candidate in matches if candidate[1] == website_price]
            if len(exact_price) == 1:
                matched_name, matched_price = exact_price[0]
                display_name = label if label != base_label else matched_name
                parsed.append((display_name, matched_price, quantity))
            else:
                # Do not trust a website price that is not an exact match for this bot’s menu.
                parsed.append((label, None, quantity))

        if not parsed or len(parsed) > 30:
            return "The website basket is empty or contains too many different items. Type menu to start an order here."

        self.cart = {}
        for name, price, quantity in parsed:
            self.cart[(name, price)] = self.cart.get((name, price), 0) + quantity
        self.customer_name = values.get("customer name", "")[:120]
        self.contact_phone = values.get("contact phone", "")[:30]
        fulfillment = values.get("fulfillment", "").casefold()
        if fulfillment in {"pickup", "delivery", "dine-in", "dine in"}:
            self.fulfillment = "dine-in" if fulfillment in {"dine-in", "dine in"} else fulfillment
        else:
            self.fulfillment = ""
        self.address = values.get("delivery address", "")[:500]

        if not self.fulfillment:
            self.stage = "fulfillment"
            return "Your website basket is ready. Would you like pickup, delivery, or dine-in?"
        if self.fulfillment == "delivery" and len(self.address) < 6:
            self.stage = "address"
            return "Your basket is ready. Please enter your delivery address."
        self.stage = "review"
        confirmation = "I’ve received your website basket. "
        if any(price is None for _, price in self.cart):
            confirmation += "Some prices need staff confirmation. "
        return confirmation + self.review()

    def item_page(self):
        end = min(self.page_start + PAGE_SIZE, len(self.items))
        lines = [self.category]
        lines.extend(
            f"{i}. {name} — {money(price) if price is not None else 'price confirmed by staff'}"
            for i, (name, price, *_) in enumerate(self.items[self.page_start:end], 1)
        )
        if end < len(self.items):
            lines.append("Type next to see more.")
        if self.page_start:
            lines.append("Type previous to go back.")
        lines.append("Choose an item number, or several at once (example: 1x2, 3). Type back for categories.")
        page_number = self.page_start // PAGE_SIZE + 1
        slug = self.category.casefold().replace(" & ", "-").replace(" ", "-")
        catalogue = ASSETS / f"catalogue-{slug}-{page_number}.jpg"
        self.response_image = catalogue.name if catalogue.is_file() else None
        return "\n".join(lines)

    def payment_instructions(self, order_id, total, fulfillment, pending_price):
        bank = os.environ.get("PAYMENT_BANK", "").strip()
        account_number = os.environ.get("PAYMENT_ACCOUNT_NUMBER", "").strip()
        account_name = os.environ.get("PAYMENT_ACCOUNT_NAME", "").strip()
        if not all((bank, account_number, account_name)):
            return (
                f"Order AP-{order_id:04d} received. Payment instructions are not available yet. "
                "Please contact staff before making a transfer."
            )
        if pending_price:
            amount_line = (
                f"Current subtotal: {money(total)}. One or more item prices are pending staff confirmation. "
                "Wait for staff to confirm the final amount before transferring."
            )
        elif fulfillment in {"pickup", "dine-in"}:
            amount_line = f"Amount to transfer: {money(total)}"
        else:
            amount_line = (
                f"Food subtotal: {money(total)}\n"
                "Delivery fee is pending staff confirmation. Wait for staff to confirm the final amount before transferring."
            )
        return (
            f"Order AP-{order_id:04d} received.\n"
            f"{amount_line}\n"
            f"Bank: {bank}\nAccount number: {account_number}\n"
            f"Account name: {account_name}\n\n"
            "After transferring the confirmed amount, reply PAID. Your order will remain pending until staff verifies the payment."
        )

    def summary(self):
        lines = []
        total = 0
        pending_price = False
        for (name, price), quantity in self.cart.items():
            if price is None:
                lines.append(f"{quantity} × {name} — price to be confirmed")
                pending_price = True
            else:
                lines.append(f"{quantity} × {name} — {money(quantity * price)}")
                total += quantity * price
        total_text = f"Subtotal: {money(total)}"
        if pending_price:
            total_text += " (plus item(s) awaiting price confirmation)"
        return "\n".join([*lines, total_text])

    def reply(self, message):
        self.response_image = None
        message = message.strip()
        command = message.casefold()
        if command.startswith("ada_place_web_order"):
            return self.accept_website_order(message)

        if command == "cancel":
            self.reset()
            return "Cart cleared. Type menu to start again."
        if command == "help":
            return "In the live bot, staff will handle help requests. Type menu to browse or cancel to clear your cart."
        if command in {"hi", "menu", "back"}:
            self.stage = "menu"
            self.response_image = "category-menu.png"
            categories = "\n".join(
                f"{i}. {name}" for i, name in enumerate(MENU, 1)
            )
            return f"Welcome to Ada Place! Pick a category.\n{categories}\nYou can add several items before checkout. Type cart to review or help for assistance."
        if command == "cart":
            self.stage = "cart"
            return self.summary() + "\nType checkout or menu." if self.cart else "Your cart is empty. Type menu."
        if command == "checkout":
            if not self.cart:
                return "Add an item first. Type menu."
            self.stage = "fulfillment"
            self.address = ""
            return "Pickup or delivery?"
        if self.stage == "item" and command in {"next", "more"}:
            if self.page_start + PAGE_SIZE < len(self.items):
                self.page_start += PAGE_SIZE
                return self.item_page()
            return "That is the last page. Choose an item number or type previous."
        if self.stage == "item" and command == "previous":
            if self.page_start:
                self.page_start = max(0, self.page_start - PAGE_SIZE)
                return self.item_page()
            return "You are on the first page. Choose an item number or type back."

        # Let customers add a batch from the visible category page in one message.
        # Example: "1x2, 3" adds two of item 1 and one of item 3.
        if self.stage == "item" and re.search(r"[,;]|\band\b|\d\s*[x×*]\s*\d", command):
            parts = re.split(r"\s*(?:[,;]|\band\b)\s*", command)
            picks = []
            for part in parts:
                match = re.fullmatch(r"(\d{1,2})(?:\s*(?:x|×|\*)\s*(\d{1,2}))?", part.strip())
                if not match:
                    picks = []
                    break
                picks.append((int(match.group(1)), int(match.group(2) or 1)))
            page_count = min(PAGE_SIZE, max(0, len(self.items) - self.page_start))
            if picks:
                if any(index < 1 or index > page_count or quantity < 1 or quantity > 99 for index, quantity in picks):
                    return f"Choose item numbers from 1 to {page_count}, with quantities from 1 to 99. Nothing was added."
                added = []
                for index, quantity in picks:
                    name, price, *_ = self.items[self.page_start + index - 1]
                    self.cart[(name, price)] = self.cart.get((name, price), 0) + quantity
                    added.append(f"{quantity} × {name}")
                self.stage = "item"
                return (
                    f"Added: {', '.join(added)}.\n\n{self.summary()}\n\n"
                    "Choose more from this category, type menu for another category, cart to review, or checkout when ready."
                )
        if self.stage == "fulfillment" and command in {"pickup", "delivery"}:
            self.fulfillment = command
            if command == "delivery":
                self.stage = "address"
                return "Enter your delivery address. Staff will confirm the delivery fee."
            return self.review()
        if self.stage == "address" and message:
            self.address = message
            return self.review()
        if self.stage == "review" and command == "place order":
            total = sum((price or 0) * qty for (_, price), qty in self.cart.items())
            pending_price = any(price is None for (_, price) in self.cart)
            order = dict(
                items=[dict(name=name, price=price, quantity=qty)
                       for (name, price), qty in self.cart.items()],
                fulfillment=self.fulfillment,
                address=self.address,
                total=total,
                price_pending=pending_price,
                payment_status="pending",
            )
            if self.customer:
                order["customer"] = self.customer
            if self.customer_name:
                order["customer_name"] = self.customer_name
            if self.contact_phone:
                order["contact_phone"] = self.contact_phone
            with self.database if self.customer is None else nullcontext():
                row = self.database.execute(
                    "INSERT INTO orders (details) VALUES (?)", (json.dumps(order),)
                )
            if self.customer:
                self.order_id = row.lastrowid
                self.stage = "payment"
                return self.payment_instructions(row.lastrowid, total, self.fulfillment, pending_price)
            self.reset()
            return f"Test order AP-{row.lastrowid:04d} received. Saved locally for review."

        if self.stage == "payment" and command == "paid" and self.order_id:
            row = self.database.execute(
                "SELECT details FROM orders WHERE id = ?", (self.order_id,)
            ).fetchone()
            if row:
                order = json.loads(row[0])
                order["payment_status"] = "reported_by_customer"
                self.database.execute(
                    "UPDATE orders SET details = ? WHERE id = ?",
                    (json.dumps(order), self.order_id),
                )
                self.stage = "payment_reported"
                return (
                    f"Thanks. Order AP-{self.order_id:04d} is marked as payment reported, "
                    "not yet verified. Staff will confirm once the transfer is checked."
                )
            return "I couldn't find that order. Please contact staff for help."
        number = int(command) if command.isascii() and command.isdecimal() and len(command) <= 3 else 0
        if self.stage == "menu" and 1 <= number <= len(MENU):
            category = list(MENU)[number - 1]
            self.category = category
            self.items = MENU[category]
            self.page_start = 0
            self.stage = "item"
            return self.item_page()
        page_count = min(PAGE_SIZE, max(0, len(self.items) - self.page_start))
        if self.stage == "item" and 1 <= number <= page_count:
            item = self.items[self.page_start + number - 1]
            self.selected = (item[0], item[1])
            self.selected_image = item[2] if len(item) > 2 else None
            self.response_image = self.selected_image
            self.stage = "quantity"
            return f"How many orders of {self.selected[0]}? Enter 1–99."
        if self.stage == "quantity" and 1 <= number <= 99:
            self.cart[self.selected] = self.cart.get(self.selected, 0) + number
            self.stage = "item"
            return (
                f"Added {number} × {self.selected[0]}. Choose another item from this list, "
                "send several at once (example: 1x2, 3), type menu for another category, "
                "cart to review, or checkout when ready."
            )
        return "Please use one of the options above, or type menu to browse."

    def review(self):
        self.stage = "review"
        details = (
            "Pickup" if self.fulfillment == "pickup" else
            "Dine-in" if self.fulfillment == "dine-in" else
            f"Delivery to {self.address}\nDelivery fee pending staff confirmation"
        )
        return f"{self.summary()}\n{details}\nType place order to submit or menu to keep shopping."


if __name__ == "__main__":
    database = sqlite3.connect(Path(__file__).with_name("test-orders.sqlite3"))
    chat = OrderChat(database)
    print(chat.reply("hi"))
    try:
        while True:
            message = input("\nYou: ")
            if message.strip().casefold() == "quit":
                break
            print(chat.reply(message))
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        database.close()
