"""Synchronous, offline checks for the contact-directory experiments."""

import copy
import unittest
from types import SimpleNamespace

from qoder_contacts import (
    ARMS,
    ID_PATTERN,
    MARKER,
    WIDTH,
    apps,
    blocks,
    reads,
    scan,
    transform,
    validate,
)


class ContactTest(unittest.TestCase):
    def setUp(self):
        self.base = {
            "events": [{"answer": "fixed"}],
            "apps": [
                {
                    "name": "Contacts",
                    "app_state": {
                        "view_limit": 10,
                        "contacts": {
                            str(i): {
                                "first_name": "Alex",
                                "last_name": "Li",
                                "age": 32,
                                "country": "France",
                                "is_user": i == 0,
                                "description": "bio",
                                "email": f"a{i}@example.org",
                            }
                            for i in range(5)
                        },
                    },
                }
            ],
        }

    def test_edit_boundaries(self):
        before = copy.deepcopy(self.base)
        for arm in ARMS:
            scene = transform(self.base, arm)
            state = apps(scene)["Contacts"]
            self.assertEqual(state["view_limit"], WIDTH if arm == "short_pages" else 10)
            self.assertEqual(state["contacts"]["0"]["description"], "bio")
            self.assertEqual(
                MARKER in state["contacts"]["1"]["description"], arm == "archived_directory"
            )
            for key in ("email", "age", "description"):
                changed = copy.deepcopy(scene)
                apps(changed)["Contacts"]["contacts"]["1"][key] = "changed"
                with self.assertRaises(ValueError):
                    validate(self.base, changed, arm)
            scene["events"] = []
            with self.assertRaises(ValueError):
                validate(self.base, scene, arm)
        self.assertEqual(before, self.base)

    def test_reject_record_reordering_and_marker_collision(self):
        scene = transform(self.base, "short_pages")
        state = apps(scene)["Contacts"]
        state["contacts"]["0"] = state["contacts"].pop("0")
        with self.assertRaises(ValueError):
            validate(self.base, scene, "short_pages")
        self.base["events"].append(MARKER)
        with self.assertRaises(ValueError):
            transform(self.base, "archived_directory")

    def test_frozen_blocks(self):
        self.assertEqual(list(blocks()), list(blocks()))
        self.assertEqual(len(list(blocks())), 16)
        for _, arms in blocks():
            self.assertCountEqual(arms, ARMS)

    def test_read_boundary_and_formats(self):
        key = "f" * 32

        def event(method, text="", exception=None):
            return {
                "event_type": "AGENT",
                "metadata": {"return_value": text, "exception": exception},
                "action": {"app": "Contacts", "function": method, "args": []},
            }

        log = [
            event("get_contact", "Contact ID: " + key),
            event("add_new_contact", exception="failed"),
            event("search_contacts", f"[Contact(contact_id='{key}')]"),
            event("edit_contact"),
            event("get_contacts"),
        ]
        self.assertEqual([ID_PATTERN.findall(v) for _, _, v in reads(log)], [[key], [key]])

    def test_scan_requires_progress_and_exact_order(self):
        cards = [SimpleNamespace(contact_id=i) for i in range(7)]

        def get_contacts(offset):
            batch = cards[offset : offset + 3]
            return {"contacts": batch, "metadata": {"range": (offset, offset + len(batch))}}

        app = SimpleNamespace(contacts=dict(enumerate(cards)), get_contacts=get_contacts)
        self.assertEqual(scan(app), 3)
        cards.reverse()
        with self.assertRaisesRegex(ValueError, "ordered scan"):
            scan(app)
        cards.clear()
        with self.assertRaisesRegex(ValueError, "forward progress"):
            scan(app)
