import unittest

import shafa


class ShafaOptionsTest(unittest.TestCase):
    def test_fractional_sizes_round_to_half(self):
        self.assertEqual(shafa._shafa_sizes(["43 1/3"]), ["43.5"])
        self.assertEqual(shafa._shafa_sizes(["36 2/3", "37 1/3", "38 2/3"]), ["36.5", "37.5", "38.5"])

    def test_plain_sizes_stay_and_duplicates_dropped(self):
        self.assertEqual(shafa._shafa_sizes(["44", "43,5", "43.5", "31.5"]), ["44", "43.5", "31.5"])

    def test_all_season_means_four_buttons_without_winter(self):
        self.assertEqual(shafa._shafa_seasons(["Всесезон"]), ["Весна", "Демісезон", "Літо", "Осінь"])

    def test_regular_seasons_capitalized(self):
        self.assertEqual(shafa._shafa_seasons(["зима", "демісезон"]), ["Зима", "Демісезон"])
        self.assertEqual(shafa._shafa_seasons(["демісезон", "всесезон"]),
                         ["Демісезон", "Весна", "Літо", "Осінь"])


if __name__ == "__main__":
    unittest.main()
