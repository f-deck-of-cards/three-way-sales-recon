"""Generate one month of synthetic daily exports for all three sources, plus the answer key.

Seeded and reproducible: running it twice gives byte-identical files.

    uv run python scripts/generate_data.py [--out samples] [--seed 20261031]

Orders are online-auction sales on a fictional marketplace. Lot titles and estimates are modelled on
public auction listings (see AUCTION_LOTS); order IDs, buyers, sellers, prices, payments and tax are
made up; card last-4 only.
"""

from __future__ import annotations

import argparse
import csv
import random
import shutil
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
MONTH_START = date(2026, 10, 1)
MONTH_END = date(2026, 10, 31)
LAST_FILE_DAY = date(2026, 11, 3)
N_ORDERS = 600
CENT = Decimal("0.01")

MKT_COLS = ["Order ID", "Event", "Event Date", "Marketplace", "Lot Title", "Buyer ID", "Seller ID",
            "Hammer Price", "Buyer Premium", "Shipping", "Sales Tax", "Total", "Currency"]
PROC_COLS = ["txn_id", "merchant_ref", "type", "created_at", "settled_on", "amount_cents", "fee_cents",
             "net_cents", "currency", "card_last4", "payout_id"]
TAX_COLS = ["Document Code", "Doc Type", "Doc Date", "Jurisdiction", "Taxable Amount", "Tax Calculated",
            "Tax Withheld", "Currency"]

US_JURISDICTIONS = [("NY-NEW YORK CITY", "0.08875"), ("CA-LOS ANGELES", "0.095"), ("TX-AUSTIN", "0.0825"),
                    ("WA-SEATTLE", "0.1025"), ("FL-MIAMI", "0.07"), ("IL-CHICAGO", "0.1025"),
                    ("MA-BOSTON", "0.0625"), ("CO-DENVER", "0.0881")]
# Lot titles and pre-sale estimates (USD low, high) modelled on public online-auction listings
# seen in November 2026. Auction houses are left out; buyers, sellers, order IDs and all
# amounts in the generated files are synthetic. Hammer prices are drawn around each lot's estimate.
AUCTION_LOTS = [
    # Fine art
    ("Paul Emile Chabas (French 1869-1937) Oil on Canvas, September Morn, Signed", 2000, 3000),
    ('Robert Natkin (1930-2010) "Redding View" Acrylic On Canvas Painting', 8000, 12000),
    ("William Trost Richards Painting", 5000, 10000),
    ("Early Italian Capriccio Painting", 3000, 5000),
    ("Mid-Century Modern Circa 1960s Abstract Expressionist Gestural Oil Painting on Canvas, Signed", 300, 500),
    ("Oil painting Floral Still Life Victor Konotopsky", 420, 600),
    ("David Leffel Painting", 3000, 5000),
    ("George Albert Frost Painting", 7000, 12000),
    ("Mabel Woodward Painting", 4000, 8000),
    ("Fabio Cipolla (Italy,1852-1935) oil painting antique", 4000, 5250),
    ("Charles Levier (French,NY,CA,1920-2003) oil painting", 3000, 3900),
    ("1970's Nicaraguan School Impasto Painting on Panel, Abstracted Group in Ochre & Terracotta", 300, 500),
    ("John Whorf Gouache Winter Landscape with Hunter 1950s", 800, 1200),
    ("Alyce Frank painting, The Kasbah", 12000, 18000),
    ("Antique Japanese Woodblock Print", 150, 400),
    ('Bronze Sculpture signed E.C. Wynne, 12 1/2 x 13 1/2 x 10", "Woodland Waltz" #34/50', 250, 600),
    # Furniture and design
    ("Pair of Thayer Coggin Vintage Swivel/Rocker Lounge Chairs, Brass-Wrapped Bases", 1800, 3000),
    ("Roger Capron, Oval Ceramic Coffee Table", 1600, 2400),
    ("Vintage Baker Furniture Company Walnut Georgian Style Bureau Bookcase/Secretary", 4000, 6000),
    ("Marc Newson Orgone Coffee Table for Capellini Furniture", 1200, 1800),
    ("Baker Furniture Velvet Easy Armchairs, Pair", 600, 800),
    ("Brown Jordan Patio Furniture Set, 4 Pcs.", 300, 500),
    ("12pc French Ormolu-Mounted Empire Style Armchairs and French Empire Style Side Chairs, Late 19th C.", 3000, 5000),
    ("MCM Cal-Style Furniture Mfg Chrome & Vinyl Chairs", 400, 600),
    ("Pair of 3 Drawer Bachelor Chests With Brass Hardware by Century Furniture", 8900, 9800),
    ("Vintage White Furniture Company Mahogany Dining Table", 1200, 1800),
    ("20th C Pair of Swedish Giltwood Side Chairs", 800, 5000),
    ("Milo Baughman Chairs Mid Century Modern Set 2", 4000, 6500),
    ("Chinese Hardstone-Inlaid and Lacquered Wood Low Table, Qing Dynasty (19th Century)", 800, 2000),
    ("Warren Platner for Knoll International Wire Base Coffee Table", 800, 1000),
    ("FINE ANTIQUE 10' x 13' TABRIZ CARPET", 2500, 5000),
    ("Fornasetti Milan Folding Screen", 1500, 3000),
    ("Antique Victorian Pier Mirror", 200, 600),
    ("ANTIQUE FRENCH KITCHEN TABLE", 300, 700),
    ("Giovanni Cenedese Modern Murano Multicolored Blown Glass Floral Chandelier", 200, 800),
    ("Antique Victor Victrola Wind-Up Phonograph Housed In An Oak Cabinet", 150, 400),
    # Watches
    ("Rolex Submariner 18K Yellow Gold and Stainless Steel Watch Ref. 16613, 1996", 10500, 14000),
    ("Patek Philippe Calatrava Oversized in 18K Gold, with Box", 9000, 12000),
    ("Rolex Oyster Perpetual Air-King Wristwatch", 4000, 6000),
    ("18K Tri-Tone Pocket Watch", 4000, 6000),
    ("SWISS 18K YELLOW GOLD-CASED KEY-WIND POCKET WATCH", 2000, 3000),
    ("Lucien Piccard 14K Gold Dress Watch", 3000, 4000),
    ("Cartier Santos Galbee Automatic Wrist Watch", 1500, 2500),
    ('Rolex Oyster Perpetual Day-Date "President" Watch in 18k', 6000, 8000),
    ("Men's Cartier 18k Louis Cartier Tank Wrist Watch Ref.2441 with Box", 2000, 4000),
    ("Breitling Bentley Motors A44362 Chronograph Watch", 2000, 4000),
    ("Movado 14k Yellow Gold Mesh Covered Womens Watch", 2500, 3500),
    ("Rolex Tudor Prince Oyster Submariner watch", 2000, 4000),
    ("14 Karat Gold Lady's Pocket Watch", 1000, 1600),
    ("Antique Open-Face Pocket Watch Made By Elgin National Watch Company With Leather Strap", 100, 300),
    # Jewelry
    ("A Sapphire and Diamond Flower Ring", 5000, 8000),
    ("1920s Art Nouveau Double Pearl Diamond and Enamel Ring", 1200, 2480),
    ("Platinum, 18K Yellow Gold, Sapphire, and Diamond Ring", 8250, 11000),
    ("Marisol Escobar Gold 'Self Portrait' Ring", 4000, 6000),
    ("18k Sugarloaf Cabochon Aquamarine Sapphire Ring", 4000, 6000),
    ("18K Yellow Gold Emerald and Diamond Ring, Size 6", 7000, 9400),
    ("Moonstone 3 Stone Ring With Emeralds Size 6.5", 1000, 2400),
    ("Navajo Sterling Turquoise Cluster Adjustable Ring", 350, 700),
    ("Diamond Ring 14Kt.", 300, 900),
    # Coins and currency
    ("1934 US $1000 Green Seal Federal Reserve Note", 2000, 3000),
    ("1893-CC Morgan Dollar UNC", 1500, 2500),
    ("1916-1945 Mercury Dime Complete Date & Mint Set (Including 1916-D), Total of 81 coins", 1500, 2000),
    ("1915-S $2.5 Panama-Pacific Gold Coin PCGS MS66", 5000, 7000),
    ("1927 US $20 Saint Gaudens Gold Coin MS67+", 4000, 6000),
    ("1889 $20 Liberty Head Gold Coin PCGS MS62", 5000, 8000),
    ("1926 $2.5 American Sesquicentennial Gold Coin NGC MS65", 1000, 1500),
    ("NEAR COMPLETE SET of 94 US Morgan Silver Dollars in 3 Whitman Albums", 6000, 8000),
    ("1877 Shield Nickel UNC-BU", 1500, 4000),
    ("10 Rouble Gold Coin Russia", 700, 1000),
    ("1982 Gold Krugerrand South African Coin", 800, 1200),
    # Porcelain and Asian art
    ("A Pair of Chinese Famille Verte Porcelain Plaques", 300, 500),
    ("A Russian Porcelain Tea Service for Six Gardner", 4000, 6000),
    ("Chinese Kangxi Blue & White Porcelain Vases, Pair", 4000, 6000),
    ("A Pair of Worcester (Barr, Flight, and Barr) Turquoise-Ground Porcelain Vases and Covers", 2000, 4000),
    ("23pc European Painted Porcelain Cabinet Plates, 19th Century", 5000, 8000),
    ("Mid 19th Century Antique Ginori Capodimonte Urns - a Pair", 1100, 2700),
    ("(2) Chinese Export porcelain plaques", 1000, 1500),
    ("Chinese Kangxi Wucai Porcelain Fish Bowl", 1500, 2500),
    ("Huanghuali Wood Brush Pot", 700, 1500),
    ("Antique Rat Netsuke", 100, 300),
    ("Antique Chinese rosewood tray", 100, 250),
    # Toys and collectibles
    ("Scarce Baby Quieter Bell Toy", 2500, 3000),
    ("Rabbit Chariot - Very Rare - Cast Iron Toy", 2500, 3500),
    ("Dog with Swiveling Head - American Tin Toy", 2500, 3500),
    ("Trick Pony Bell Ringer - Iron Toy", 900, 1200),
    ("Late-19th C. French Mechanical Racing Cyclists Toy", 900, 1200),
    ('Rare "Green Cab Co." Taxi Toy', 4500, 5500),
    ("Noah's Ark Sunday Toy with Carved Hull", 3000, 4000),
    ("Hey Hey - The Chicken Snatcher Windup Toy - Scarce", 550, 750),
    ("Great 1920s Gendron Packard Toy Pedal Car", 700, 1000),
    ("Early 1900s Reuge French Musical Coquette Automaton Doll, Mechanical Music Box", 800, 1500),
    ("Louis Vuitton Mid 20th c. Vintage Hard-Sided Suitcase in Red Grained Leather", 600, 1500),
    ("Antique sword, French model 1822 light cavalry sword, brass guard, wood grip, Chatellerault 1853", 400, 800),
]


def money(v) -> Decimal:
    return Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_dollars(v: Decimal, currency: str, style: str = "minus") -> str:
    """Marketplace style: '$1,234.50', '-$45.00' or '(45.00)'."""
    sym = {"USD": "$", "GBP": "£", "EUR": "€"}[currency]
    body = f"{abs(v):,.2f}"
    if v < 0:
        return f"({body})" if style == "paren" else f"-{sym}{body}"
    return f"{sym}{body}"


def cents(v: Decimal) -> str:
    return str(int((v * 100).to_integral_value()))


@dataclass
class Order:
    id: str
    marketplace: str
    buyer: str
    seller: str
    title: str
    currency: str
    jurisdiction: str
    rate: Decimal
    hammer: Decimal
    premium: Decimal
    shipping: Decimal
    sale_dt: datetime  # local, tz-aware
    case: str = "clean"
    expected_status: str = "reconciled"
    expected_detail: str = ""
    rounding: bool = False
    note: str = ""

    @property
    def taxable(self) -> Decimal:
        return self.hammer + self.premium + self.shipping

    @property
    def tax(self) -> Decimal:
        return money(self.taxable * self.rate)

    @property
    def total(self) -> Decimal:
        return self.taxable + self.tax


@dataclass
class Out:
    """Rows per source, each tagged with the date of the daily file it belongs to."""

    mkt: list = field(default_factory=list)
    proc: list = field(default_factory=list)
    tax: list = field(default_factory=list)


class Generator:
    def __init__(self, seed: int):
        self.rng = random.Random(seed)
        self.out = Out()
        self.txn_ids: set[str] = set()
        self.orders: list[Order] = []
        self.orphans: list[dict] = []
        self.paren_style_count = 0
        self.cards: dict[str, str] = {}  # one card per order

    # ---------- helpers ----------
    def txn_id(self) -> str:
        while True:
            t = f"txn_{self.rng.getrandbits(48):012x}"
            if t not in self.txn_ids:
                self.txn_ids.add(t)
                return t

    def lot(self) -> tuple[str, Decimal]:
        """Pick a lot and a hammer price around its estimate, rounded to a typical bid increment."""
        r = self.rng
        title, low, high = r.choice(AUCTION_LOTS)
        roll = r.random()
        if roll < 0.15:      # passed the low estimate only just, or sold under it
            raw = r.uniform(low * 0.6, low)
        elif roll < 0.90:    # within the estimate
            raw = r.uniform(low, high)
        else:                # bidding war
            raw = r.uniform(high, high * 2.2)
        step = 10 if raw < 1000 else 50 if raw < 5000 else 100 if raw < 10000 else 250
        return title, money(max(step, round(raw / step) * step))

    def ref(self, order_id: str) -> str:
        roll = self.rng.random()
        if roll < 0.18:
            return f"ORD-{order_id}"
        if roll < 0.22:
            return f" {order_id} "
        return order_id

    def neg_style(self) -> str:
        self.paren_style_count += 1
        return "paren" if self.paren_style_count % 2 == 0 else "minus"

    # ---------- row writers ----------
    def mkt_row(self, o: Order, event: str, day: date, hammer, premium, shipping, tax, total):
        style = self.neg_style()
        f = lambda v: fmt_dollars(v, o.currency, style)  # noqa: E731
        self.out.mkt.append((day, {
            "Order ID": o.id, "Event": event, "Event Date": day.strftime("%m/%d/%Y"),
            "Marketplace": o.marketplace, "Lot Title": o.title, "Buyer ID": o.buyer, "Seller ID": o.seller,
            "Hammer Price": f(hammer), "Buyer Premium": f(premium), "Shipping": f(shipping),
            "Sales Tax": f(tax), "Total": f(total), "Currency": o.currency,
        }))

    def proc_row(self, o_id: str, o_currency: str, kind: str, local_dt: datetime, amount: Decimal,
                 fee: Decimal = Decimal("0"), ref: str | None = None, pending_first: bool | None = None):
        day = local_dt.date()
        settle = day + timedelta(days=self.rng.choice([1, 1, 2]))
        row = {
            "txn_id": self.txn_id(), "merchant_ref": self.ref(o_id) if ref is None else ref, "type": kind,
            "created_at": local_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "settled_on": settle.isoformat(), "amount_cents": cents(amount), "fee_cents": cents(fee),
            "net_cents": cents(amount - fee), "currency": o_currency,
            "card_last4": self.cards.setdefault(o_id, f"{self.rng.randint(0, 9999):04d}"),
            "payout_id": f"po_{settle:%Y%m%d}",
        }
        if pending_first is None:
            pending_first = self.rng.random() < 0.10
        self.out.proc.append((day, row, pending_first))
        return row

    def tax_row(self, o: Order, code: str, doc_type: str, day: date, taxable: Decimal, tax: Decimal):
        self.out.tax.append((day, {
            "Document Code": code, "Doc Type": doc_type, "Doc Date": day.strftime("%d/%m/%Y"),
            "Jurisdiction": o.jurisdiction, "Taxable Amount": f"{taxable:.2f}", "Tax Calculated": f"{tax:.2f}",
            "Tax Withheld": f"{tax:.2f}", "Currency": o.currency,
        }))

    # ---------- orders ----------
    def make_orders(self):
        r = self.rng
        buyers = [f"B-{r.randint(10000, 99999)}" for _ in range(340)]
        sellers = [f"S-{r.randint(1000, 9999)}" for _ in range(60)]
        days = (MONTH_END - MONTH_START).days + 1
        for i in range(N_ORDERS):
            oid = str(10001 + i)
            day = MONTH_START + timedelta(days=min(days - 1, i * days // N_ORDERS))
            hour = r.randint(8, 19)
            sale_dt = datetime.combine(day, time(hour, r.randint(0, 59), r.randint(0, 59)), TZ)
            jur, rate = r.choice(US_JURISDICTIONS)
            title, hammer = self.lot()
            self.orders.append(Order(
                id=oid, marketplace="Marketplace", buyer=r.choice(buyers),
                seller=r.choice(sellers), title=title, currency="USD", jurisdiction=jur, rate=Decimal(rate),
                hammer=hammer, premium=money(hammer * Decimal("0.15")),
                shipping=money(Decimal(r.randint(500, 9000)) / 100), sale_dt=sale_dt,
            ))

    def sale(self, o: Order, charge_amount=None, tax_amount=None, charge_dt=None, invoice_day=None,
             charge=True, invoice=True, charge_ref=None):
        self.mkt_row(o, "SALE", o.sale_dt.date(), o.hammer, o.premium, o.shipping, o.tax, o.total)
        if charge:
            amt = o.total if charge_amount is None else charge_amount
            fee = money(amt * Decimal("0.029") + Decimal("0.30"))
            dt = charge_dt or (o.sale_dt + timedelta(minutes=self.rng.randint(1, 20)))
            self.proc_row(o.id, o.currency, "charge", dt, amt, fee, ref=charge_ref)
        if invoice:
            self.tax_row(o, o.id, "SalesInvoice", invoice_day or o.sale_dt.date(), o.taxable,
                         o.tax if tax_amount is None else tax_amount)

    def later(self, o: Order, days: int) -> datetime:
        d = o.sale_dt.date() + timedelta(days=days)
        return datetime.combine(d, time(self.rng.randint(9, 17), self.rng.randint(0, 59)), TZ)

    def refund(self, o: Order, full: bool, in_processor=True, in_tax=True, n=1):
        when = self.later(o, self.rng.randint(1, 6))
        if full:
            h, p, s = o.hammer, o.premium, o.shipping
            event = "REFUND"
        else:
            h = money(o.hammer * Decimal(self.rng.choice(["0.10", "0.15", "0.20", "0.25", "0.30"])))
            p, s = Decimal("0.00"), Decimal("0.00")
            event = "PARTIAL_REFUND"
        taxable = h + p + s
        tax = money(taxable * o.rate)
        total = taxable + tax
        self.mkt_row(o, event, when.date(), -h, -p, -s, -tax, -total)
        if in_processor:
            self.proc_row(o.id, o.currency, "refund", when + timedelta(days=self.rng.randint(0, 3), hours=1), -total)
        if in_tax:
            self.tax_row(o, f"{o.id}-R{n}", "ReturnInvoice", when.date() + timedelta(days=self.rng.randint(0, 3)),
                         taxable, tax)
        return total

    def cancel(self, o: Order):
        when = self.later(o, self.rng.randint(0, 2))
        self.mkt_row(o, "CANCEL", when.date(), -o.hammer, -o.premium, -o.shipping, -o.tax, -o.total)
        self.proc_row(o.id, o.currency, "refund", when + timedelta(hours=2), -o.total)
        self.tax_row(o, f"{o.id}-R1", "ReturnInvoice", when.date() + timedelta(days=self.rng.randint(0, 1)),
                     o.taxable, o.tax)

    def shipping_change(self, o: Order, decrease: bool, in_processor=True, in_tax=True):
        when = self.later(o, self.rng.randint(1, 4))
        delta = -money(Decimal(self.rng.randint(5, 20))) if decrease else money(Decimal(self.rng.randint(5, 25)))
        delta = max(delta, -o.shipping)
        tax = money(delta * o.rate)
        total = delta + tax
        self.mkt_row(o, "SHIPPING_ADJ", when.date(), Decimal("0.00"), Decimal("0.00"), delta, tax, total)
        if in_processor:
            kind = "refund" if decrease else "adjustment"
            self.proc_row(o.id, o.currency, kind, when + timedelta(days=self.rng.randint(0, 1), hours=1), total)
        if in_tax:
            self.tax_row(o, f"{o.id}-A1", "Adjustment", when.date() + timedelta(days=self.rng.randint(0, 2)), delta, tax)

    # ---------- planting ----------
    def plant(self):
        r = self.rng
        orders = self.orders
        by_day = defaultdict(list)
        for o in orders:
            by_day[o.sale_dt.date()].append(o)
        early = [o for o in orders if o.sale_dt.date() <= date(2026, 10, 20)]
        r.shuffle(early)
        pool = iter(early)

        def take(case, status="reconciled", detail="", note=""):
            o = next(pool)
            o.case, o.expected_status, o.expected_detail, o.note = case, status, detail, note
            return o

        plan = []  # (order, action)
        for i in range(8):
            plan.append((take("refund_full_reflected"), lambda o: self.refund(o, True)))
        for i in range(16):
            plan.append((take("partial_refund_reflected"), lambda o: self.refund(o, False)))
        for i in range(4):
            full = i < 2
            plan.append((take("refund_missing_in_processor", "refund_not_reflected", "processor"),
                         lambda o, full=full: self.refund(o, full, in_processor=False)))
        for i in range(4):
            full = i < 2
            plan.append((take("refund_missing_in_tax_vendor", "refund_not_reflected", "tax_vendor"),
                         lambda o, full=full: self.refund(o, full, in_tax=False)))
        for i in range(4):
            plan.append((take("cancel_reflected"), lambda o: self.cancel(o)))
        for i in range(10):
            dec = i < 5
            plan.append((take("shipping_decrease_reflected" if dec else "shipping_increase_reflected"),
                         lambda o, dec=dec: self.shipping_change(o, dec)))
        for i in range(2):
            plan.append((take("shipping_missing_in_processor", "shipping_change_not_reflected", "processor"),
                         lambda o, i=i: self.shipping_change(o, i == 0, in_processor=False)))
        for i in range(2):
            plan.append((take("shipping_missing_in_tax_vendor", "shipping_change_not_reflected", "tax_vendor"),
                         lambda o, i=i: self.shipping_change(o, i == 0, in_tax=False)))
        for i in range(3):
            plan.append((take("chargeback_reversed" if i == 0 else "chargeback", "chargeback"),
                         lambda o, i=i: self.chargeback(o, reversed_=i == 0)))

        special: dict[str, list[Order]] = defaultdict(list)
        for case, status, detail, n in [
            ("duplicate_charge", "possible_duplicate_charge", "", 2),
            ("rounding_processor_1c", "reconciled", "", 3),
            ("rounding_tax_1c", "reconciled", "", 2),
            ("blank_ref_matched", "matched_by_amount_date", "", 2),
            ("blank_ref_ambiguous", "missing_in_processor", "", 1),
            ("missing_in_processor", "missing_in_processor", "", 3),
            ("missing_in_tax_vendor", "missing_in_tax_vendor", "", 3),
            ("payment_mismatch", "amount_mismatch_payments", "", 3),
            ("tax_mismatch", "amount_mismatch_tax", "", 3),
        ]:
            for _ in range(n):
                special[case].append(take(case, status, detail))

        # GBP and EUR orders (clean).
        for o, cur, jur, rate in [(next(pool), "GBP", "UK-VAT", "0.20"), (next(pool), "EUR", "DE-VAT", "0.19")]:
            o.case, o.currency, o.jurisdiction, o.rate = f"currency_{cur.lower()}", cur, jur, Decimal(rate)

        # Timing differences: sold late on Oct 31; one leg lands in November.
        late = by_day[MONTH_END]
        for i, o in enumerate(late[:4]):
            leg = "processor" if i < 2 else "tax_vendor"
            o.case, o.expected_status, o.expected_detail = f"timing_{leg}", "reconciled_timing_difference", leg
            o.sale_dt = datetime.combine(MONTH_END, time(22, 30 + i * 5), TZ)
        # Time-zone trap: Oct 31 evening local is Nov 1 in UTC. These must stay clean.
        for o in late[4:10]:
            o.case = "clean_utc_crosses_midnight"
            o.sale_dt = datetime.combine(MONTH_END, time(20 + (int(o.id) % 3), r.randint(0, 50)), TZ)

        # Ambiguous blank ref: make a second order with the same total within 1 day, missing in processor.
        x = special["blank_ref_ambiguous"][0]
        y = special["missing_in_processor"][0]
        y.sale_dt = x.sale_dt + timedelta(days=1)
        y.hammer, y.premium, y.shipping, y.rate, y.jurisdiction = x.hammer, x.premium, x.shipping, x.rate, x.jurisdiction
        y.note = f"same total as {x.id}, so {x.id}'s blank-ref charge has two candidates"

        planned = {id(o) for o, _ in plan} | {id(o) for v in special.values() for o in v}
        # ---- emit rows ----
        for o in orders:
            if id(o) in planned:
                continue
            if o.case.startswith("timing_processor"):
                self.sale(o, charge_dt=datetime.combine(date(2026, 11, 1), time(0, 20 + int(o.id) % 30), TZ))
            elif o.case.startswith("timing_tax"):
                self.sale(o, invoice_day=date(2026, 11, 1))
            else:
                self.sale(o)
        for o, action in plan:
            self.sale(o)
            action(o)
        for o in special["duplicate_charge"]:
            self.sale(o)
            self.proc_row(o.id, o.currency, "charge", o.sale_dt + timedelta(hours=r.randint(2, 20)), o.total,
                          money(o.total * Decimal("0.029") + Decimal("0.30")))
        for i, o in enumerate(special["rounding_processor_1c"]):
            o.rounding = True
            self.sale(o, charge_amount=o.total + (CENT if i % 2 == 0 else -CENT))
        for i, o in enumerate(special["rounding_tax_1c"]):
            o.rounding = True
            self.sale(o, tax_amount=o.tax + (CENT if i % 2 == 0 else -CENT))
        for o in special["blank_ref_matched"]:
            self.sale(o, charge_ref="")
        self.sale(x, charge_ref="")
        x.note = f"blank merchant_ref charge has two candidates ({x.id}, {y.id}); left unmatched"
        for o in special["missing_in_processor"]:
            self.sale(o, charge=False)
        for o in special["missing_in_tax_vendor"]:
            self.sale(o, invoice=False)
        for o, delta in zip(special["payment_mismatch"], ["5.00", "-12.50", "20.00"]):
            o.note = f"processor charged {delta} vs marketplace total"
            self.sale(o, charge_amount=o.total + Decimal(delta))
        for o, delta in zip(special["tax_mismatch"], ["1.25", "-3.40", "0.75"]):
            o.note = f"tax vendor calculated {delta} vs marketplace sales tax"
            self.sale(o, tax_amount=o.tax + Decimal(delta))

        # Orphans: records with no marketplace order.
        for oid, ref in [("10901", "10901"), ("10902", "ORD-10902")]:
            dt = datetime.combine(date(2026, 10, 14), time(13, int(oid) % 60), TZ)
            row = self.proc_row(oid, "USD", "charge", dt, Decimal("312.40"), Decimal("9.36"), ref=ref)
            self.orphans.append({"order_id": oid, "status": "missing_in_marketplace", "case": "orphan_processor",
                                 "note": f"processor charge {row['txn_id']} with no marketplace order"})
        ghost = Order(id="10903", marketplace="", buyer="", seller="", title="", currency="USD",
                      jurisdiction="TX-AUSTIN", rate=Decimal("0.0825"), hammer=Decimal("200.00"),
                      premium=Decimal("30.00"), shipping=Decimal("12.00"),
                      sale_dt=datetime.combine(date(2026, 10, 22), time(12), TZ))
        self.tax_row(ghost, "10903", "SalesInvoice", ghost.sale_dt.date(), ghost.taxable, ghost.tax)
        self.orphans.append({"order_id": "10903", "status": "missing_in_marketplace", "case": "orphan_tax",
                             "note": "tax invoice with no marketplace order"})
        blank_txn = [row for (_, row, _) in self.out.proc if row["merchant_ref"] == "" and
                     row["amount_cents"] == cents(x.total) and row["currency"] == x.currency]
        assert len(blank_txn) == 1
        self.orphans.append({"order_id": f"UNREF-{blank_txn[0]['txn_id'].upper()}", "status": "missing_in_marketplace",
                             "case": "blank_ref_unmatched_orphan",
                             "note": f"blank merchant_ref charge, two candidate orders ({x.id}, {y.id})"})
        self._check_candidates(special, x, y)

    def chargeback(self, o: Order, reversed_: bool):
        cb = self.later(o, self.rng.randint(7, 10))
        self.proc_row(o.id, o.currency, "chargeback", cb, -o.total, Decimal("15.00"))
        if reversed_:
            self.proc_row(o.id, o.currency, "chargeback_reversal", cb + timedelta(days=4), o.total)
            o.note = "chargeback reversed: nets to zero but still shown to Finance"

    def _check_candidates(self, special, x, y):
        """Assert the secondary-match setup is exactly as the answer key says."""
        no_proc = [o for o in self.orders if o in special["missing_in_processor"] or o in special["blank_ref_matched"]
                   or o is x]
        for o in special["blank_ref_matched"] + [x]:
            cands = [c for c in no_proc if c.total == o.total and c.currency == o.currency
                     and abs((c.sale_dt.date() - o.sale_dt.date()).days) <= 2]
            want = 1 if o is not x else 2
            assert len(cands) == want, (o.id, [c.id for c in cands])

    # ---------- files ----------
    def write(self, out_dir: Path):
        data = out_dir / "data"
        for sub in ("marketplace", "processor", "tax"):
            d = data / sub
            if d.exists():
                shutil.rmtree(d)
            d.mkdir(parents=True)
        r = self.rng
        days = [MONTH_START + timedelta(days=i) for i in range((LAST_FILE_DAY - MONTH_START).days + 1)]

        # Marketplace: one file per day; ~6% of the previous day's rows repeat (overlapping export).
        mkt_by_day = defaultdict(list)
        for day, row in self.out.mkt:
            mkt_by_day[day].append(row)
        prev = []
        for day in days:
            rows = [x for x in prev if r.random() < 0.06] + mkt_by_day.get(day, [])
            bom = day == date(2026, 10, 7)
            self._csv(data / "marketplace" / f"marketplace_orders_{day:%Y-%m-%d}.csv", MKT_COLS, rows, bom=bom)
            prev = mkt_by_day.get(day, [])

        # Processor: rows first appear in the file for their local creation day. Some first appear as
        # pending (no settled_on / payout_id) and come back settled in the next day's file (a new version).
        proc_by_day = defaultdict(list)
        for day, row, pending_first in self.out.proc:
            if pending_first:
                proc_by_day[day].append({**row, "settled_on": "", "payout_id": ""})
                proc_by_day[day + timedelta(days=1)].insert(0, row)
            else:
                proc_by_day[day].append(row)
        prev = []
        for day in days:
            todays = proc_by_day.get(day, [])
            rows = [x for x in prev if r.random() < 0.05 and x["settled_on"]] + todays
            self._csv(data / "processor" / f"processor_settlement_{day:%Y%m%d}.csv", PROC_COLS, rows,
                      totals=day == date(2026, 10, 15))
            prev = todays

        tax_by_day = defaultdict(list)
        for day, row in self.out.tax:
            tax_by_day[day].append(row)
        prev = []
        for day in days:
            rows = [x for x in prev if r.random() < 0.06] + tax_by_day.get(day, [])
            self._csv(data / "tax" / f"tax_vendor_export_{day:%Y-%m-%d}.csv", TAX_COLS, rows,
                      blank_lines=day == date(2026, 10, 12))

        self._broken(out_dir)
        self._answer_key(out_dir)

    @staticmethod
    def _csv(path: Path, cols, rows, bom=False, totals=False, blank_lines=False):
        with open(path, "w", newline="", encoding="utf-8-sig" if bom else "utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for i, row in enumerate(rows):
                w.writerow(row)
                if blank_lines and i == len(rows) // 2:
                    fh.write("\r\n")
            if totals:
                sums = {c: str(sum(int(r[c]) for r in rows)) for c in ("amount_cents", "fee_cents", "net_cents")}
                w.writerow({"txn_id": "TOTAL", **sums})
            if blank_lines:
                fh.write("\r\n\r\n")

    def _broken(self, out_dir: Path):
        broken = out_dir / "broken"
        if broken.exists():
            shutil.rmtree(broken)
        broken.mkdir(parents=True)
        src = out_dir / "data" / "processor" / "processor_settlement_20261016.csv"
        with open(src, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        cols = [c for c in PROC_COLS if c != "amount_cents"]
        with open(broken / "processor_settlement_20261016.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        src = out_dir / "data" / "tax" / "tax_vendor_export_2026-10-18.csv"
        with open(src, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        for i, bad in zip((1, 3, 5), ("31/02/2026", "2026-10-18", "18th Oct")):
            rows[i]["Doc Date"] = bad
        with open(broken / "tax_vendor_export_2026-10-18.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=TAX_COLS)
            w.writeheader()
            w.writerows(rows)

    def _answer_key(self, out_dir: Path):
        rows = []
        for o in self.orders:
            rows.append({"order_id": o.id, "marketplace": o.marketplace, "currency": o.currency,
                         "expected_status": o.expected_status, "expected_detail": o.expected_detail,
                         "rounding_within_tolerance": "yes" if o.rounding else "no", "planted_case": o.case,
                         "note": o.note})
        for orphan in self.orphans:
            rows.append({"order_id": orphan["order_id"], "marketplace": "", "currency": "USD",
                         "expected_status": orphan["status"], "expected_detail": "",
                         "rounding_within_tolerance": "no", "planted_case": orphan["case"], "note": orphan["note"]})
        cols = list(rows[0])
        with open(out_dir / "answer_key.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
        status_counts = Counter(r["expected_status"] for r in rows)
        case_counts = Counter(r["planted_case"] for r in rows)
        with open(out_dir / "answer_key_summary.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["kind", "name", "count"])
            for k in sorted(status_counts):
                w.writerow(["expected_status", k, status_counts[k]])
            for k in sorted(case_counts):
                w.writerow(["planted_case", k, case_counts[k]])
            w.writerow(["total", "marketplace_orders", len(self.orders)])
            w.writerow(["total", "rows_in_answer_key", len(rows)])
            w.writerow(["total", "rounding_within_tolerance", sum(o.rounding for o in self.orders)])


def generate(out_dir: Path, seed: int = 20261031) -> Path:
    g = Generator(seed)
    g.make_orders()
    g.plant()
    g.write(out_dir)
    return out_dir


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent / "samples"))
    ap.add_argument("--seed", type=int, default=20261031)
    args = ap.parse_args()
    out = generate(Path(args.out), args.seed)
    print(f"Wrote sample files and answer key to {out}")


if __name__ == "__main__":
    main()
