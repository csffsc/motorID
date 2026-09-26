import os
import tempfile
import unittest

from site_config import CENTER_LAT, CENTER_LON, load_center


class SiteConfigTests(unittest.TestCase):
    def test_committed_center_is_the_field_site(self):
        self.assertEqual(CENTER_LAT, 42.52862)
        self.assertEqual(CENTER_LON, -71.34803)

    def test_missing_file_names_the_path(self):
        missing = "/tmp/motorid-missing-site.yaml"
        with self.assertRaises(FileNotFoundError) as caught:
            load_center(missing)
        self.assertIn(missing, str(caught.exception))

    def test_comments_are_ignored_and_non_numeric_names_the_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "config.yaml")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("# alternate site\ncenter_lat: 42.5\n\ncenter_lon: -71.1\n")
            lat, lon = load_center(path)
            self.assertEqual(lat, 42.5)
            self.assertEqual(lon, -71.1)

            with open(path, "w", encoding="utf-8") as handle:
                handle.write("center_lat: south\ncenter_lon: -71.1\n")
            with self.assertRaises(ValueError) as caught:
                load_center(path)
            self.assertIn(path, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
