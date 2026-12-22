import unittest
from unittest.mock import patch
from confirmation_preview import fields,preview


class PreviewTests(unittest.TestCase):
    def test_fee_is_not_total(self):
        data=fields(["使用料　１，２００円","空き面数：３面","予約面数 1面"])
        self.assertEqual(data,dict(fee_yen=1200,additional_yen=None,total_yen=None,available=3,requested=1))

    def test_official_split_fee_row(self):
        data=fields(["使用料 1,000円　附属料金 1,000円"])
        self.assertEqual((data["fee_yen"],data["additional_yen"]),(1000,1000))
        self.assertIsNone(data["total_yen"])

    def test_total_and_fee(self):
        data=fields(["料金 500円","合計金額：1,500円"])
        self.assertEqual((data["fee_yen"],data["total_yen"]),(500,1500))

    def test_conflict(self):
        self.assertIsNone(fields(["合計金額 500円","合計金額 800円"])["total_yen"])

    def test_no_guessing(self):
        for line in ("最大4面","キャンセル料 100円","空き面数 3面","料金は1,000円から","合計 1,00円"):
            data=fields([line])
            self.assertIsNone(data["requested"])
            self.assertIsNone(data["fee_yen"])
            self.assertIsNone(data["total_yen"])

    @patch("confirmation_preview.sync_playwright")
    def test_off_only(self,browser):
        with patch.dict("os.environ",dict(BOOKING_MODE="OFF",BOOKING_SUBMIT="YES",BOOKING_SINGLE_TEST="NO")):
            with self.assertRaises(ValueError):
                preview("2026-12-24","昭和SC第1競技場","18:00-21:00")
        browser.assert_not_called()


if __name__=="__main__":
    unittest.main()
