import unittest
from unittest import mock

from shared.okx import FUNDING_BILLS_PATH, PAGE_SIZE, OkxClient


def bills(newest: int, count: int) -> list:
    return [{"billId": str(i), "ts": str(i)} for i in range(newest, newest - count, -1)]


class GetAllTest(unittest.TestCase):
    def fetch(self, path, pages, params):
        client = OkxClient("key", "secret", "passphrase")
        calls = []

        def get(_path, sent):
            calls.append(dict(sent))
            return pages[len(calls) - 1]

        with mock.patch.object(client, "get", side_effect=get):
            return client.get_all(path, params), calls

    def test_funding_history_pages_by_bill_id(self):
        rows, calls = self.fetch(FUNDING_BILLS_PATH, [bills(500, PAGE_SIZE), bills(400, 3)], None)

        self.assertEqual(len(rows), PAGE_SIZE + 3)
        self.assertEqual([c["pagingType"] for c in calls], ["2", "2"])
        self.assertEqual(calls[1]["after"], "401")

    def test_begin_is_filtered_locally_and_stops_paging(self):
        rows, calls = self.fetch("/api/v5/account/bills-archive", [bills(500, PAGE_SIZE), bills(400, PAGE_SIZE)],
                                 {"begin": "351"})

        self.assertEqual((rows[0]["ts"], rows[-1]["ts"]), ("500", "351"))
        self.assertEqual(len(calls), 2)
        self.assertFalse(any("begin" in c for c in calls))


if __name__ == "__main__":
    unittest.main()
