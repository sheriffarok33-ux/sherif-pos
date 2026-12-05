import unittest
from unittest.mock import patch

from sherif_cloud_connection import cloud_storage_enabled, connection_url, CloudConfigurationError
from sherif_cloud_identity import classify_setup_state


class CloudRuntimeTests(unittest.TestCase):
    def test_windows_always_keeps_sqlite(self):
        self.assertFalse(cloud_storage_enabled(
            secrets={'SHERIF_STORAGE_BACKEND': 'postgresql'},
            environ={'SHERIF_SUPABASE_DATABASE_URL': 'postgresql://unused'},
            platform='nt'))

    def test_online_defaults_to_postgresql_and_local_override_is_explicit(self):
        self.assertTrue(cloud_storage_enabled(secrets={}, environ={}, platform='posix'))
        self.assertFalse(cloud_storage_enabled(
            secrets={}, environ={'SHERIF_STORAGE_BACKEND': 'sqlite'}, platform='posix'))

    def test_connection_requires_the_dedicated_setting(self):
        with self.assertRaises(CloudConfigurationError):
            connection_url(secrets={}, environ={})

    def test_connection_requires_verified_tls_and_supported_host(self):
        url = 'postgresql://testuser:testpass@db.example.supabase.co:5432/sherif?sslmode=verify-full'
        self.assertEqual(connection_url(secrets={'SHERIF_SUPABASE_DATABASE_URL': url}, environ={}), url)
        bad = 'postgresql://sherif:secret@db.example.supabase.co:5432/sherif?sslmode=require'
        with self.assertRaises(CloudConfigurationError):
            connection_url(secrets={'SHERIF_SUPABASE_DATABASE_URL': bad}, environ={})

    def test_tenant_state_never_calls_database_failure_empty(self):
        self.assertEqual(classify_setup_state(False, 0, 0, ''), 'empty')
        self.assertEqual(classify_setup_state(True, 0, 0, ''), 'ready')
        self.assertEqual(classify_setup_state(False, 1, 0, ''), 'existing')
        self.assertEqual(classify_setup_state(False, 0, 1, ''), 'existing')
        self.assertEqual(classify_setup_state(False, 0, 0, 'Existing Co'), 'existing')
        self.assertEqual(classify_setup_state(False, 0, 0, '', 1), 'existing')


if __name__ == '__main__':
    unittest.main()
