import unittest
from unittest import mock

from diversification import afranga_diversification as afranga

PAGE = '<input type="hidden" name="_token" value="t"><input name="one_time_password">'


def response(url, text=PAGE):
    return mock.Mock(url=url, text=text, headers={})


class LoginOutcomeTest(unittest.TestCase):
    def login(self, *posts):
        session = mock.Mock()
        session.get.return_value = response(afranga.LOGIN_URL)
        session.post.side_effect = posts
        with mock.patch.object(afranga, "AFRANGA_TOTP_SECRET", "JBSWY3DPEHPK3PXP"):
            afranga.login(session)
        return session

    def test_codes_left_on_the_2fa_page_are_a_failure(self):
        with self.assertRaisesRegex(RuntimeError, "rejected the TOTP code"):
            self.login(response(afranga.LOGIN_URL), *[response(afranga.TWO_FA_URL)] * 3)

    def test_suspended_logins_fail_without_sending_a_code(self):
        # Suspended right after the password, then right after a code.
        with self.assertRaisesRegex(RuntimeError, "suspended"):
            self.login(response(afranga.SUSPENDED_URL))
        with self.assertRaisesRegex(RuntimeError, "suspended"):
            self.login(response(afranga.LOGIN_URL), response(afranga.SUSPENDED_URL))


if __name__ == "__main__":
    unittest.main()
