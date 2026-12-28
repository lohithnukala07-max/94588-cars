"""Focused tests for collector.dedupe."""
from __future__ import annotations

import copy
import hashlib
import re
import unittest

from collector.dedupe import (
    dedupe_listings,
    normalize_dealer_name,
    normalize_text,
    normalize_trim,
)


def make_listing(**overrides):
    """Build a complete normalized listing; tests override what they need."""
    number = overrides.pop("_n", 1)
    base = {
        "source": "odohunt",
        "source_name": "OdoHunt",
        "source_id": f"odo-{number}",
        "listing_id": f"odohunt:odo-{number}",
        "url": f"https://example.test/listing/{number}",
        "vin": "1HGCV1F34LA000001",
        "year": 2022,
        "make": "Honda",
        "model": "Accord",
        "trim": "EX",
        "price": 25000,
        "previous_price": None,
        "price_note": None,
        "mileage": 30000,
        "condition": "used",
        "body_type": "Sedan",
        "fuel_type": "Gasoline",
        "transmission": "CVT",
        "drivetrain": "FWD",
        "exterior_color": "Gray",
        "interior_color": "Black",
        "dealer_name": "Dealer One",
        "seller_type": "dealer",
        "address": "1 Main St",
        "city": "Fremont",
        "state": "CA",
        "zip": "94538",
        "dealer_phone": "(510) 555-0100",
        "latitude": 37.55,
        "longitude": -122.0,
        "distance_miles": 20.0,
        "photo_url": f"https://example.test/photo/{number}.jpg",
        "date_listed": "2026-12-20",
        "last_seen": "2026-12-27T05:00:00Z",
        "title_status": None,
        "market_value": None,
        "deal_label": None,
        "description": None,
    }
    base.update(overrides)
    if "listing_id" not in overrides:
        base["listing_id"] = f"{base['source']}:{base['source_id']}"
    return base


def no_vin(**overrides):
    overrides.setdefault("vin", None)
    overrides.setdefault("seller_type", "dealer")
    return make_listing(**overrides)


class NormalizationTests(unittest.TestCase):
    def test_text_helpers(self):
        self.assertEqual(normalize_text("  Mercedes-Benz  C-Class!! "), "mercedes benz c class")
        self.assertEqual(normalize_dealer_name("AutoNation Honda Fremont, LLC."), "autonation honda fremont")
        self.assertEqual(normalize_dealer_name("Pells Auto Sales Inc"), "pells auto sales")
        self.assertEqual(normalize_trim("LX 4dr Sedan"), "lx")
        self.assertEqual(normalize_trim("4-door Sport 4dr SUV"), "sport")
        self.assertEqual(normalize_trim("XLT Crew Cab Pickup"), "xlt")
        self.assertEqual(normalize_trim("Cargo Van"), "")
        self.assertEqual(normalize_trim("Base"), "base")
        self.assertEqual(normalize_trim("Limited AWD"), "limited awd")
        self.assertEqual(normalize_trim("XLE"), "xle")
        self.assertEqual(normalize_trim("Crew Cab"), "")


class VinDedupeTests(unittest.TestCase):
    def test_vin_merge_picks_lowest_and_lists_other_showrooms(self):
        listings = [
            no_vin(_n=1, vin="1HGCV1F34LA000001", dealer_name="Dealer One", source="odohunt", price=25000, last_seen="2026-12-27T05:00:00Z"),
            no_vin(_n=2, vin="1HGCV1F34LA000001", dealer_name="Dealer Two", source="craigslist", source_name="Craigslist", price=23500, distance_miles=35.5, city="San Jose", last_seen="2026-12-27T06:00:00Z"),
            no_vin(_n=3, vin="1HGCV1F34LA000001", dealer_name="Dealer Three", source="autosxchange", source_name="AutosXchange", price=24200, distance_miles=10.0, city="Dublin", last_seen="2026-12-27T04:00:00Z"),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        self.assertEqual(car["key"], "vin:1HGCV1F34LA000001")
        self.assertEqual(car["vin"], "1HGCV1F34LA000001")
        self.assertEqual(car["price"], 23500)
        self.assertEqual(car["dealer_name"], "Dealer Two")
        self.assertEqual(car["city"], "San Jose")
        self.assertEqual(car["url"], listings[1]["url"])
        self.assertEqual(car["offer_count"], 3)
        self.assertEqual(car["offer_count_raw"], 3)
        self.assertEqual([o["price"] for o in car["other_offers"]], [24200, 25000])
        self.assertEqual([o["dealer_name"] for o in car["other_offers"]], ["Dealer Three", "Dealer One"])
        self.assertEqual(car["sources"], ["autosxchange", "craigslist", "odohunt"])
        self.assertEqual(car["last_seen"], "2026-12-27T06:00:00Z")
        self.assertEqual(
            set(car["other_offers"][0].keys()),
            {
                "dealer_name", "seller_type", "price", "city", "state", "zip",
                "distance_miles", "dealer_phone", "address", "url", "source",
                "source_name", "vin", "last_seen", "photo_url", "date_listed",
                "previous_price", "also_from",
            },
        )
        self.assertEqual(car["other_offers"][0]["also_from"], ["autosxchange"])
        self.assertNotIn("Dealer Two", [o["dealer_name"] for o in car["other_offers"]])

    def test_same_dealer_duplicate_sources_collapse_to_one_offer(self):
        listings = [
            no_vin(
                _n=1,
                source="odohunt",
                dealer_name="AutoNation Honda Fremont",
                price=24000,
                mileage=30000,
                dealer_phone=None,
                address=None,
                exterior_color=None,
                source_id="vin-odo",
            ),
            no_vin(
                _n=2,
                source="autosxchange",
                source_name="AutosXchange",
                dealer_name="AutoNation Honda Fremont, LLC",
                price=24000,
                mileage=30000,
                dealer_phone="(510) 445-5300",
                address="4300 Peralta Blvd, Fremont, CA",
                exterior_color="Gray",
                source_id="vin-ax",
            ),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        self.assertEqual(car["offer_count"], 1)
        self.assertEqual(car["offer_count_raw"], 2)
        self.assertEqual(car["other_offers"], [])
        self.assertEqual(car["source"], "autosxchange")
        self.assertEqual(car["dealer_phone"], "(510) 445-5300")
        self.assertEqual(car["sources"], ["autosxchange", "odohunt"])

        # A cheaper listing from that same showroom must win.
        cheaper = copy.deepcopy(listings[0])
        cheaper["price"] = 23000
        cheaper["source_id"] = "vin-odo-cheap"
        cheaper["listing_id"] = "odohunt:vin-odo-cheap"
        car2 = dedupe_listings([listings[1], cheaper])[0]
        self.assertEqual(car2["price"], 23000)
        self.assertEqual(car2["offer_count"], 1)
        self.assertEqual(car2["sources"], ["autosxchange", "odohunt"])

    def test_equal_price_tie_breaks(self):
        # More complete listing wins at equal price.
        sparse = no_vin(_n=1, dealer_name="Dealer Sparse", price=20000, dealer_phone=None, exterior_color=None, interior_color=None, condition=None, body_type=None, fuel_type=None, transmission=None, drivetrain=None, address=None)
        rich = no_vin(_n=2, dealer_name="Dealer Rich", price=20000)
        car = dedupe_listings([sparse, rich])[0]
        self.assertEqual(car["dealer_name"], "Dealer Rich")
        self.assertEqual(car["offer_count"], 2)

        # Equal completeness: closer dealer wins (None distance sorts last).
        far = no_vin(_n=3, dealer_name="Dealer Far", price=21000, distance_miles=60.0)
        near = no_vin(_n=4, dealer_name="Dealer Near", price=21000, distance_miles=5.0)
        unknown = no_vin(_n=5, dealer_name="Dealer Unknown", price=21000, distance_miles=None)
        car = dedupe_listings([far, unknown, near])[0]
        self.assertEqual(car["dealer_name"], "Dealer Near")
        self.assertEqual([o["price"] for o in car["other_offers"]], [21000, 21000])
        # Unknown distance sorts after a known distance among equal prices.
        self.assertEqual([o["dealer_name"] for o in car["other_offers"]], ["Dealer Far", "Dealer Unknown"])

        # Equal price, completeness and distance: source priority A > O > C.
        odo = no_vin(_n=6, source="odohunt", dealer_name="Dealer Odo", price=22000, distance_miles=12.0)
        ax = no_vin(_n=7, source="autosxchange", source_name="AutosXchange", dealer_name="Dealer AX", price=22000, distance_miles=12.0)
        cl = no_vin(_n=8, source="craigslist", source_name="Craigslist", dealer_name="Dealer CL", price=22000, distance_miles=12.0)
        car = dedupe_listings([cl, odo, ax])[0]
        self.assertEqual(car["dealer_name"], "Dealer AX")

    def test_placeholder_dealer_names_do_not_collapse_different_sellers(self):
        listings = [
            no_vin(_n=1, source="craigslist", source_name="Craigslist", dealer_name="Craigslist seller", seller_type=None, price=15000),
            no_vin(_n=2, source="craigslist", source_name="Craigslist", dealer_name="Craigslist seller", seller_type=None, price=16000),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        self.assertEqual(car["offer_count"], 2)
        self.assertEqual(car["price"], 15000)
        self.assertEqual(len(car["other_offers"]), 1)


class NearMatchTests(unittest.TestCase):
    def test_no_vin_near_match_inside_tolerance_lowest_price_wins(self):
        listings = [
            no_vin(_n=1, trim="LX 4dr Sedan", price=22000, mileage=30000, dealer_name="Dealer One"),
            no_vin(_n=2, trim="LX", price=20500, mileage=30600, dealer_name="Dealer Two", distance_miles=31.0),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        self.assertTrue(car["key"].startswith("fp:"))
        self.assertRegex(car["key"], r"^fp:[0-9a-f]{12}$")
        self.assertEqual(car["price"], 20500)
        self.assertEqual(car["dealer_name"], "Dealer Two")
        self.assertEqual(car["trim"], "LX")
        self.assertEqual(car["offer_count"], 2)
        self.assertEqual(car["other_offers"][0]["dealer_name"], "Dealer One")
        self.assertEqual(car["other_offers"][0]["price"], 22000)

    def test_same_spec_merges_regardless_of_mileage_but_trim_or_model_mismatch_does_not(self):
        base = no_vin(_n=1, trim="LX", price=22000, mileage=30000, dealer_name="Dealer One")
        far = no_vin(_n=2, trim="LX", price=21000, mileage=30900, dealer_name="Dealer Two")
        other_trim = no_vin(_n=3, trim="Sport", price=21500, mileage=30000, dealer_name="Dealer Three")
        other_model = no_vin(_n=4, model="Civic", trim="LX", price=21500, mileage=30000, dealer_name="Dealer Four")
        cars = dedupe_listings([base, far, other_trim, other_model])
        self.assertEqual(len(cars), 3)
        self.assertEqual([c["price"] for c in cars], [21000, 21500, 21500])
        merged = next(c for c in cars if c["price"] == 21000)
        self.assertEqual(merged["offer_count"], 2)
        self.assertEqual(merged["dealer_name"], "Dealer Two")

    def test_same_spec_merges_different_vins_but_different_drivetrain_stays_separate(self):
        fwd = no_vin(_n=1, vin="1HGCV1F34LA000001", trim="LX", drivetrain="FWD", price=15000, mileage=5000, dealer_name="Dealer A")
        fwd2 = no_vin(_n=2, vin="1HGCV1F34LA000002", trim="LX", drivetrain="FWD", price=15500, mileage=100000, dealer_name="Dealer B")
        awd = no_vin(_n=3, vin="1HGCV1F34LA000003", trim="LX", drivetrain="AWD", price=17000, mileage=5000, dealer_name="Dealer C")
        cars = dedupe_listings([fwd, fwd2, awd])
        self.assertEqual(len(cars), 2)
        spec_car = next(c for c in cars if c["key"].startswith("spec:"))
        self.assertEqual(spec_car["price"], 15000)
        self.assertEqual(spec_car["offer_count"], 2)
        self.assertEqual(len(spec_car["other_offers"]), 1)
        self.assertEqual(cars[-1]["drivetrain"], "AWD")

    def test_no_vin_listing_attaches_to_vin_cluster(self):
        listings = [
            no_vin(_n=1, vin="1HGCV1F34LA000001", trim="EX 4dr Sedan", price=25000, mileage=30000, dealer_name="Dealer One"),
            no_vin(_n=2, vin=None, trim="EX", price=23000, mileage=30100, dealer_name="Dealer Two", city="Oakland", distance_miles=25.0),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        self.assertEqual(car["key"], "vin:1HGCV1F34LA000001")
        self.assertEqual(car["vin"], "1HGCV1F34LA000001")
        self.assertEqual(car["price"], 23000)
        self.assertEqual(car["dealer_name"], "Dealer Two")
        self.assertEqual(car["city"], "Oakland")
        self.assertEqual(car["offer_count"], 2)
        self.assertEqual(len(car["other_offers"]), 1)
        self.assertEqual(car["other_offers"][0]["dealer_name"], "Dealer One")
        self.assertEqual(car["other_offers"][0]["vin"], "1HGCV1F34LA000001")
        self.assertEqual(car["sources"], ["odohunt"])

    def test_same_spec_three_offers_across_vins_merge_lowest_price_wins(self):
        listings = [
            no_vin(_n=1, vin="1HGCV1F34LA000001", trim="EX", price=25000, mileage=30000, dealer_name="Dealer A"),
            no_vin(_n=2, vin="1HGCV1F34LA000002", trim="EX", price=25500, mileage=30000, dealer_name="Dealer B"),
            no_vin(_n=3, vin=None, trim="EX", price=24000, mileage=30000, dealer_name="Dealer C"),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        self.assertEqual(car["price"], 24000)
        self.assertEqual(car["dealer_name"], "Dealer C")
        self.assertEqual(car["offer_count"], 3)
        self.assertTrue(car["key"].startswith("spec:"))
        self.assertEqual({o["vin"] for o in car["other_offers"]}, {"1HGCV1F34LA000001", "1HGCV1F34LA000002"})

    def test_same_spec_same_dealer_collapses_into_one_showroom_offer(self):
        listings = [
            no_vin(_n=1, vin="1HGCV1F34LA000001", trim="EX", price=25000, mileage=30000, dealer_name="Dealer A, Inc."),
            no_vin(_n=2, vin="1HGCV1F34LA000002", trim="EX", price=25500, mileage=30000, dealer_name="Dealer B"),
            no_vin(_n=3, vin=None, trim="EX 4dr Sedan", price=24000, mileage=30001, dealer_name="Dealer A LLC"),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual(len(cars), 1)
        car = cars[0]
        # Same normalized dealer collapses into one showroom offer.
        self.assertEqual(car["price"], 24000)
        self.assertEqual(car["offer_count"], 2)
        self.assertEqual(car["offer_count_raw"], 3)
        self.assertEqual([(o["dealer_name"], o["price"]) for o in car["other_offers"]], [("Dealer B", 25500)])

    def test_private_seller_safety_and_missing_trim_safety(self):
        # Different real private seller names must not merge without VIN.
        alice = no_vin(_n=1, seller_type="private", dealer_name="Alice", price=18000, mileage=40000)
        bob = no_vin(_n=2, seller_type="private", dealer_name="Bob", price=17500, mileage=40000)
        cars = dedupe_listings([alice, bob])
        self.assertEqual(len(cars), 2)

        # Same named private seller may merge without VIN.
        alice2 = no_vin(_n=3, seller_type="private", dealer_name="Alice", price=17000, mileage=40100)
        cars = dedupe_listings([alice, alice2])
        self.assertEqual(len(cars), 1)
        self.assertEqual(cars[0]["price"], 17000)
        self.assertEqual(cars[0]["offer_count"], 1)
        self.assertEqual(cars[0]["offer_count_raw"], 2)

        # A trim made only of body words normalizes empty: never near-match.
        a = no_vin(_n=4, trim="4dr Sedan", price=14000, mileage=60000, dealer_name="Dealer A")
        b = no_vin(_n=5, trim="Sedan", price=14500, mileage=60000, dealer_name="Dealer B")
        cars = dedupe_listings([a, b])
        self.assertEqual(len(cars), 2)
        self.assertEqual(len({c["key"] for c in cars}), 2)

    def test_private_placeholders_never_false_merge_without_vin(self):
        # Two anonymous private-seller posts could be different cars, so a
        # placeholder name must not make them near-match into one car.  They
        # stay separate; real dealer no-VIN near matches are covered above.
        a = no_vin(_n=1, seller_type="private", dealer_name="Private seller", price=18000, mileage=40000)
        b = no_vin(_n=2, seller_type="private", dealer_name="Private seller", price=17500, mileage=40050)
        cars = dedupe_listings([a, b])
        self.assertEqual(len(cars), 2)
        self.assertEqual(sum(1 for c in cars if c["offer_count"] >= 1), 2)


class CanonicalCarTests(unittest.TestCase):
    def test_missing_spec_fields_filled_but_best_dealer_and_contacts_kept(self):
        best = no_vin(
            _n=1,
            dealer_name="Best Dealer",
            seller_type="dealer",
            price=24000,
            city="Hayward",
            address=None,
            dealer_phone=None,
            url="https://best.example/car",
            photo_url=None,
            condition=None,
            body_type=None,
            fuel_type=None,
            transmission=None,
            drivetrain=None,
            exterior_color=None,
            interior_color="Tan",
            previous_price=None,
            market_value=None,
            deal_label=None,
            price_note="plus taxes",
            title_status=None,
            description=None,
            last_seen="2026-12-27T05:00:00Z",
        )
        other = no_vin(
            _n=2,
            dealer_name="Other Dealer",
            price=26000,
            city="San Jose",
            address="99 Other Rd",
            dealer_phone="(408) 555-0199",
            url="https://other.example/car",
            photo_url="https://other.example/photo.jpg",
            condition="used",
            body_type="Sedan",
            fuel_type="Gasoline",
            transmission="CVT",
            drivetrain="FWD",
            exterior_color="Blue",
            interior_color="Gray",
            previous_price=27000,
            market_value=26500,
            deal_label="Good deal",
            price_note="other note",
            title_status="clean",
            description="One owner, clean title.",
            last_seen="2026-12-27T08:30:00+00:00",
        )
        car = dedupe_listings([best, other])[0]
        # Filled spec fields.
        self.assertEqual(car["condition"], "used")
        self.assertEqual(car["body_type"], "Sedan")
        self.assertEqual(car["fuel_type"], "Gasoline")
        self.assertEqual(car["transmission"], "CVT")
        self.assertEqual(car["drivetrain"], "FWD")
        self.assertEqual(car["exterior_color"], "Blue")
        self.assertEqual(car["title_status"], "clean")
        self.assertEqual(car["description"], "One owner, clean title.")
        # Best offer's own values stay (including its non-empty interior).
        self.assertEqual(car["interior_color"], "Tan")
        self.assertEqual(car["price"], 24000)
        self.assertEqual(car["dealer_name"], "Best Dealer")
        self.assertEqual(car["city"], "Hayward")
        self.assertEqual(car["dealer_phone"], None)
        self.assertEqual(car["address"], None)
        self.assertEqual(car["url"], "https://best.example/car")
        self.assertEqual(car["photo_url"], None)
        self.assertEqual(car["previous_price"], None)
        self.assertEqual(car["market_value"], None)
        self.assertEqual(car["deal_label"], None)
        self.assertEqual(car["price_note"], "plus taxes")
        self.assertEqual(car["last_seen"], "2026-12-27T08:30:00+00:00")
        self.assertEqual(car["other_offers"][0]["dealer_phone"], "(408) 555-0199")

    def test_key_stability_repeatability_and_no_input_mutation(self):
        listings = [
            no_vin(_n=1, trim="LX 4dr Sedan", price=22000, mileage=30000, dealer_name="Dealer One"),
            no_vin(_n=2, trim="LX", price=20500, mileage=30600, dealer_name="Dealer Two"),
            no_vin(_n=3, vin="2HGFE2F25TH640996", model="Civic", price=21000, dealer_name="Dealer Three"),
        ]
        snapshot = copy.deepcopy(listings)
        first = dedupe_listings(listings)
        second = dedupe_listings(listings)
        self.assertEqual(listings, snapshot)
        self.assertEqual([c["key"] for c in first], [c["key"] for c in second])
        self.assertEqual([c["price"] for c in first], [20500, 21000])

        no_vin_car = next(c for c in first if c["dealer_name"] == "Dealer Two")
        expected = hashlib.sha1(b"2022|honda|accord|lx|30600").hexdigest()[:12]
        self.assertEqual(no_vin_car["key"], "fp:" + expected)
        vin_car = next(c for c in first if c["key"].startswith("vin:"))
        self.assertEqual(vin_car["key"], "vin:2HGFE2F25TH640996")
        self.assertEqual(vin_car["vin"], "2HGFE2F25TH640996")

        # Input was also not mutated by price coercion on an odd input.
        odd = no_vin(_n=9, price="12345", year="2021", mileage="41000")
        odd_snapshot = copy.deepcopy(odd)
        dedupe_listings([odd])
        self.assertEqual(odd, odd_snapshot)

    def test_output_sorted_by_price_then_distance_then_key(self):
        listings = [
            no_vin(_n=1, vin="1HGCV1F34LA000001", trim="LX", price=20000, distance_miles=40.0, dealer_name="A"),
            no_vin(_n=2, vin="1HGCV1F34LA000002", trim="Sport", price=20000, distance_miles=10.0, dealer_name="B"),
            no_vin(_n=3, vin="1HGCV1F34LA000003", trim="Touring", price=20000, distance_miles=10.0, dealer_name="E"),
            no_vin(_n=4, vin="1HGCV1F34LA000004", trim="Base", price=15000, distance_miles=90.0, dealer_name="C"),
            no_vin(_n=5, vin="1HGCV1F34LA000005", trim="EX", price=20000, distance_miles=None, dealer_name="D"),
        ]
        cars = dedupe_listings(listings)
        self.assertEqual([c["dealer_name"] for c in cars], ["C", "B", "E", "A", "D"])
        self.assertEqual([c["key"] for c in cars[1:3]], ["vin:1HGCV1F34LA000002", "vin:1HGCV1F34LA000003"])

    def test_skips_listings_without_usable_price(self):
        good = no_vin(_n=1, price=15000)
        bad = no_vin(_n=2, price=None, dealer_name="Dealer Two")
        zero = no_vin(_n=3, price=0, dealer_name="Dealer Three")
        cars = dedupe_listings([good, bad, zero])
        self.assertEqual(len(cars), 1)
        self.assertEqual(cars[0]["price"], 15000)
        self.assertEqual(cars[0]["offer_count_raw"], 1)


if __name__ == "__main__":
    unittest.main()
