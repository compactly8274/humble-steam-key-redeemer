import requests
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from fuzzywuzzy import fuzz
import steam.webauth as wa
from steam.enums import EResult
import csv
import time
import pickle
from pwinput import pwinput
import os
import json
import re
import sys
import traceback
import html
import calendar
import unicodedata
import webbrowser
from base64 import b64encode
import atexit
import signal
from http.client import responses

#patch steam webauth for password feedback
wa.getpass = pwinput

# Patch steam webauth to report why a login was refused.
# Valve answers a rejected BeginAuthSessionViaCredentials with HTTP 200 and an empty
# {"response":{}} body, putting the real reason in the x-eresult header. The library
# ignores that header and indexes resp['response']['client_id'], so every refusal
# surfaced as an opaque KeyError instead of "wrong password".
ERESULT_CHECKED_METHODS = {"BeginAuthSessionViaCredentials"}
MAX_STEAM_PASSWORD_ATTEMPTS = 3
steam_refusals = {"invalid_password": 0}


def steam_api_error(method, eresult, message):
    try:
        result = EResult(int(eresult))
    except (TypeError, ValueError):
        result = None

    detail = message or (result.name if result else f"x-eresult={eresult}")

    if result == EResult.InvalidPassword:
        steam_refusals["invalid_password"] += 1
        if steam_refusals["invalid_password"] >= MAX_STEAM_PASSWORD_ATTEMPTS:
            # Steam reports a bad username with this same code, so stop looping and
            # let the user re-check the name rather than retyping the password forever.
            return wa.WebAuthException(
                f"Steam rejected these credentials {steam_refusals['invalid_password']} times. "
                "Check that 'Steam Username' is your account login name, not your email address."
            )
        # cli_login catches LoginIncorrect and re-prompts for the password.
        return wa.LoginIncorrect(
            "Steam rejected these credentials. Note that 'Steam Username' is your "
            "account login name, not the email address you sign in with."
        )
    if result == EResult.RateLimitExceeded:
        return wa.WebAuthException(
            "Steam is rate-limiting login attempts from this IP. Wait ~30 minutes and retry."
        )
    return wa.WebAuthException(f"Steam refused {method}: {detail}")


def send_api_request(data, steam_api_interface, steam_api_method, steam_api_version):
    url = wa.API_URL.format(steam_api_interface, steam_api_method, steam_api_version)

    if steam_api_method == "GetPasswordRSAPublicKey":  # GET, everything else is POST
        res = requests.get(url, timeout=10, headers=wa.API_HEADERS, params=data)
    else:
        res = requests.post(url, timeout=10, headers=wa.API_HEADERS, data=data)
    res.raise_for_status()

    try:
        body = res.json()
    except ValueError:
        raise wa.WebAuthException(
            f"Steam returned a non-JSON response for {steam_api_method} "
            f"(HTTP {res.status_code}): {res.text[:200]}"
        )

    # Only guard the credentials call -- the 2FA poll relies on an empty response
    # to signal "still waiting", and must keep raising KeyError for the library.
    if steam_api_method in ERESULT_CHECKED_METHODS and not body.get("response"):
        raise steam_api_error(
            steam_api_method,
            res.headers.get("x-eresult"),
            res.headers.get("x-error_message"),
        )

    return body


wa.WebAuth.send_api_request = staticmethod(send_api_request)

ERROR_LOG_FILE = "error.log"

# Per-app name lookups are rate-limited by Steam; see fetch_app_names.
APPDETAILS_MAX_LOOKUPS = 50
APPDETAILS_DELAY = 0.3

# ICommunityService/GetApps takes app ids in bulk. 400 per request overruns
# the URI length limit (HTTP 414); 200 is comfortably under it.
GETAPPS_BATCH = 200
GETAPPS_DELAY = 0.3

# Steam counts an already-owned key as a failed activation and allows only
# ~10 failures an hour, so attempts are spaced rather than fired back to back.
REDEEM_DELAY = 3
# Steam occasionally answers the activation POST with connection-accepted and
# then never sends a body. requests' default timeout is INFINITE, so without
# this the run hangs forever on one key (seen live at 17:17 and 17:24 on
# PAYDAY 2 - Lycanwulf...)
STEAM_REDEEM_TIMEOUT = (30, 180)
# Default for every other Steam API GET (catalog, userdata, GetApps, search).
STEAM_API_TIMEOUT = 90

# The 53 wait-loop below re-submits the same key roughly every minute.
# Bound the whole wait: a lockout that outlasts this should end the run
# instead of spinning forever.
RATE_LIMIT_MAX_WAIT = 90 * 60

# Set in __main__. None while the module is merely imported, so log() stays quiet
# for anything that pulls these helpers in without wanting a log file.
LOG_STREAM = None
_output_files = {}


def log(message):
    """Append a timestamped line to error.log.

    The log is the run's only record once the console scrolls away, so it carries
    progress and decisions as well as failures. Writes are line-buffered and
    flushed: a run that dies mid-way still leaves everything up to that point.
    """
    if LOG_STREAM is None:
        return
    try:
        LOG_STREAM.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        LOG_STREAM.flush()
    except Exception:
        # Logging must never be the thing that breaks a run.
        pass


def _open_output_file(filename, newline=None):
    if filename not in _output_files:
        _output_files[filename] = open(
            filename, "a", encoding="utf-8-sig", newline=newline
        )
    return _output_files[filename]


def close_output_files():
    for f in _output_files.values():
        try:
            f.close()
        except Exception:
            pass
    _output_files.clear()


# Humble endpoints
HUMBLE_LOGIN_PAGE = "https://www.humblebundle.com/login"
HUMBLE_KEYS_PAGE = "https://www.humblebundle.com/home/library"
HUMBLE_SUB_PAGE = "https://www.humblebundle.com/subscription/"

HUMBLE_LOGIN_API = "https://www.humblebundle.com/processlogin"
HUMBLE_REDEEM_API = "https://www.humblebundle.com/humbler/redeemkey"
HUMBLE_ORDERS_API = "https://www.humblebundle.com/api/v1/user/order"
HUMBLE_ORDER_DETAILS_API = "https://www.humblebundle.com/api/v1/order/"
HUMBLE_SUB_API = "https://www.humblebundle.com/api/v1/subscriptions/humble_monthly/subscription_products_with_gamekeys/"

HUMBLE_PAY_EARLY = "https://www.humblebundle.com/subscription/payearly"
HUMBLE_CHOOSE_CONTENT = "https://www.humblebundle.com/humbler/choosecontent"

# Steam endpoints
STEAM_KEYS_PAGE = "https://store.steampowered.com/account/registerkey"
STEAM_USERDATA_API = "https://store.steampowered.com/dynamicstore/userdata/"
STEAM_REDEEM_API = "https://store.steampowered.com/account/ajaxregisterkey/"
# ISteamApps/GetAppList was removed by Valve (404 "Method 'GetAppList' not found").
# IStoreService/GetAppList is the replacement but requires a Web API key, so the
# key-less endpoints below are used when no key is configured.
STEAM_APP_LIST_API = "https://api.steampowered.com/IStoreService/GetAppList/v1/"
STEAM_APP_DETAILS_API = "https://store.steampowered.com/api/appdetails"
STEAM_APP_SEARCH_API = "https://steamcommunity.com/actions/SearchApps/"
STEAM_GETAPPS_API = "https://api.steampowered.com/ICommunityService/GetApps/v1/"
STEAM_API_KEY_FILE = "steam_api_key.txt"
STEAM_OWNEDGAMES_API = "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"

# May actually be able to do without these, but for now they're in.
# Per-game ownership prompts, restored with --interactive. Off by default: with
# the matching below, the prompt only ever fired on wrong candidates.
INTERACTIVE_MATCHING = False

def find_dict_keys(node, kv, parent=False):
    if isinstance(node, list):
        for i in node:
            for x in find_dict_keys(i, kv, parent):
               yield x
    elif isinstance(node, dict):
        if kv in node:
            if parent:
                yield node
            else:
                yield node[kv]
        for j in node.values():
            for x in find_dict_keys(j, kv, parent):
                yield x

getHumbleOrders = '''
var done = arguments[arguments.length - 1];
var list = '%optional%';
if (list){
    list = JSON.parse(list);
} else {
    list = [];
}
var getHumbleOrderDetails = async (list) => {
  const HUMBLE_ORDERS_API_URL = 'https://www.humblebundle.com/api/v1/user/order';
  const HUMBLE_ORDER_DETAILS_API = 'https://www.humblebundle.com/api/v1/order/';

  try {
    var orders = []
    if(list.length){
      orders = list.map(item => ({ gamekey: item }));
    } else {
      const response = await fetch(HUMBLE_ORDERS_API_URL);
      orders = await response.json();
    }
    const orderDetailsPromises = orders.map(async (order) => {
      const orderDetailsUrl = `${HUMBLE_ORDER_DETAILS_API}${order['gamekey']}?all_tpkds=true`;
      const orderDetailsResponse = await fetch(orderDetailsUrl);
      const orderDetails = await orderDetailsResponse.json();
      return orderDetails;
    });

    const settled = await Promise.allSettled(orderDetailsPromises);
    const orderDetailsArray = settled
      .filter(s => s.status === 'fulfilled')
      .map(s => s.value);
    const failed = settled.filter(s => s.status === 'rejected');
    if (failed.length) {
      console.error('Humble order detail fetches failed: ' + failed.length + ' of ' + settled.length);
    }
    if (failed.length && !orderDetailsArray.length) {
      // The old code returned [] whenever any single fetch failed, turning
      // the whole library into a silent no-op run. A total failure now gets
      // a marker object that the Python side refuses loudly.
      return {humble_orders_fetch_failed: true, failed: failed.length,
              reason: String(failed[0].reason)};
    }
    return orderDetailsArray;
  } catch (error) {
    console.error('Error:', error);
    return {humble_orders_fetch_failed: true, failed: 0, reason: String(error)};
  }
};

getHumbleOrderDetails(list).then(r => {done(r)});
'''

class SeleniumPostError(Exception):
    """A POST run in the browser did not complete with a readable response."""

fetch_cmd = '''
var done = arguments[arguments.length - 1];
try {{
    var formData = new FormData();
    const jsonData = JSON.parse(atob('{formData}'));

    for (const key in jsonData) {{
        formData.append(key,jsonData[key])
    }}

    fetch("{url}", {{
        "headers": {{
            "csrf-prevention-token": "{csrf}"
        }},
        "body": formData,
        "method": "POST"
    }})
    .then(r => {{
        // Answer with the raw body: r.json() rejects on HTML/error pages and
        // the rejection was swallowed, leaving done() uncalled until
        // Selenium's script timeout killed the whole run. Python now parses
        // the text.
        r.text().then( v=>{{done([r.status,v])}} )
    }})
    .catch(e => done(["NETWORK_ERROR",String(e)]));
}} catch (e) {{
    done(["JS_ERROR",String(e)]);
}}
'''

def perform_post(driver,url,payload):
    json_payload = b64encode(json.dumps(payload).encode('utf-8')).decode('ascii')
    csrf = driver.get_cookie('csrf_cookie')
    csrf = csrf['value'] if csrf is not None else ''
    if csrf is None:
        csrf = ''
    try:
        status, body = driver.execute_async_script(
            fetch_cmd.format(formData=json_payload, url=url, csrf=csrf)
        )
    except WebDriverException as e:
        # Covers TimeoutException: the callback never settled, so the exact
        # server reply is unknown -- surface that instead of a bare traceback.
        raise SeleniumPostError(
            f"script in the browser did not complete for {url} ({type(e).__name__})"
        )

    if status in ("NETWORK_ERROR", "JS_ERROR"):
        raise SeleniumPostError(f"{status} for {url}: {body}")

    # Body arrives as text; parse it here so an HTML/Cloudflare error page
    # becomes a labelled failure instead of an unsettled promise.
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        parsed = None
    return status, parsed

def process_quit(driver):
    def quit_on_exit(*args):
        driver.quit()

    atexit.register(quit_on_exit)
    signal.signal(signal.SIGTERM,quit_on_exit)
    signal.signal(signal.SIGINT,quit_on_exit)

def get_headless_driver():
    possibleDrivers = [(webdriver.Firefox,webdriver.FirefoxOptions),(webdriver.Chrome,webdriver.ChromeOptions)]
    driver = None

    exceptions = []
    for d,opt in possibleDrivers:
        try:
            options = opt()
            if d == webdriver.Chrome:
                options.add_argument("--headless=new")
            else:
                options.add_argument("-headless")
            driver = d(options=options)
            # A slow-but-legit POST must not be cut at Selenium's ~30s
            # script-timeout default and kill the run with it.
            driver.set_script_timeout(60)
            process_quit(driver) # make sure driver closes when we close
            return driver
        except WebDriverException as e:
            exceptions.append(('chrome:' if d == webdriver.Chrome else 'firefox:',e))
            continue
    cls()
    print("This script needs either Chrome or Firefox to be installed and the respective Web Driver for it to be configured (usually simplest is by placing it in the folder with the script)")
    print("")
    print("https://www.browserstack.com/guide/geckodriver-selenium-python")
    print("")
    print("Potential configuration hints:")
    for browser,exception in exceptions:
        print("")
        print(browser,exception.msg)

    try:
        time.sleep(30)
    except KeyboardInterrupt:
        pass
    sys.exit(1)

MODE_PROMPT = """Welcome to the Humble Exporter!
Which key export mode would you like to use?

[1] Auto-Redeem
[2] Export keys
[3] Humble Choice chooser
[4] Verify keys (report-only: compares Humble to your live Steam ownership)
"""
def prompt_mode(order_details,humble_session):
    mode = None
    while mode not in ["1","2","3","4"]:
        print(MODE_PROMPT)
        mode = input("Choose 1, 2, 3, or 4: ").strip()
        if mode in ["1","2","3","4"]:
            return mode
        print("Invalid mode")
    return mode


STEAM_KEY_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-")

def valid_steam_key(key):
    # Steam keys are in the format of AAAAA-BBBBB-CCCCC -- uppercase A-Z0-9,
    # compared case-insensitively here. Dashes-only junk, punctuation or
    # unicode digits are not redeemable product keys.
    if not isinstance(key, str):
        return False
    key_parts = key.split("-")
    return (
        len(key) == 17
        and len(key_parts) == 3
        and all(len(part) == 5 for part in key_parts)
        and set(key.upper()) <= STEAM_KEY_CHARS
    )


# add_cookie only accepts these, and rejects the call outright on anything else.
SELENIUM_COOKIE_FIELDS = (
    "name", "value", "path", "domain", "secure", "httpOnly", "expiry", "sameSite",
)

# The cookie that actually carries a Humble session. Humble issues it with a
# 90-day lifetime, so a saved session should survive far longer than one run.
HUMBLE_AUTH_COOKIE = "_simpleauth_sess"


def sanitize_cookie(cookie):
    """Make a stored cookie acceptable to add_cookie, or None to skip it.

    geckodriver raises on an invalid cookie, and because the cookies were
    restored in one unguarded loop, a single rejected tracker cookie discarded
    the whole saved session and forced a fresh login every run.
    """
    if not isinstance(cookie, dict):
        return None

    clean = {
        field: cookie[field]
        for field in SELENIUM_COOKIE_FIELDS
        if cookie.get(field) is not None
    }
    if not clean.get("name"):
        return None

    expiry = clean.get("expiry")
    if expiry is not None:
        try:
            expiry = int(expiry)
        except (TypeError, ValueError):
            clean.pop("expiry")
        else:
            if expiry <= time.time():
                # Already expired. The browser would drop it anyway, and
                # short-lived ones like Cloudflare's __cf_bm are always stale by
                # the next run.
                return None
            clean["expiry"] = expiry

    # SameSite=None is only legal alongside Secure; Firefox raises
    # UnableToSetCookieException otherwise. Humble's analytics cookies are all
    # stored this way. Drop the attribute and let the browser default apply.
    if str(clean.get("sameSite", "")).lower() == "none" and not clean.get("secure"):
        clean.pop("sameSite", None)

    return clean


def saved_auth_cookie_state(cookie_file):
    """Report on the stored Humble auth cookie: (present, seconds_remaining)."""
    try:
        with open(cookie_file, "rb") as f:
            cookies = pickle.load(f)
    except Exception:
        return False, 0
    for cookie in cookies if isinstance(cookies, list) else []:
        if isinstance(cookie, dict) and cookie.get("name") == HUMBLE_AUTH_COOKIE:
            expiry = cookie.get("expiry")
            if expiry is None:
                return True, 0  # session cookie, no stated lifetime
            try:
                return True, int(expiry) - int(time.time())
            except (TypeError, ValueError):
                return True, 0
    return False, 0


def try_recover_cookies(cookie_file, session):
    try:
        with open(cookie_file, "rb") as f:
            cookies = pickle.load(f)
    except Exception:
        return False

    if type(session) is requests.Session:
        # handle Steam session
        try:
            session.cookies.update(cookies)
            return True
        except Exception:
            return False

    # handle WebDriver -- one cookie at a time, so a rejection costs only that
    # cookie rather than the session it came with.
    restored, rejected, skipped = 0, 0, 0
    for cookie in cookies if isinstance(cookies, list) else []:
        clean = sanitize_cookie(cookie)
        if clean is None:
            skipped += 1
            continue
        try:
            session.add_cookie(clean)
            restored += 1
        except Exception as e:
            rejected += 1
            log(f"cookie {clean.get('name')!r} rejected: {type(e).__name__}")

    log(
        f"{cookie_file}: restored {restored}, rejected {rejected}, "
        f"skipped {skipped} (expired or unusable)"
    )
    return restored > 0


def export_cookies(cookie_file, session):
    try:
        if type(session) is requests.Session:
            # handle Steam session
            cookies = session.cookies
        else:
            # handle WebDriver
            cookies = session.get_cookies()
        with open(cookie_file, "wb") as f:
            pickle.dump(cookies, f)
        return True
    except Exception:
        return False

is_logged_in = '''
var done = arguments[arguments.length-1];

fetch("https://www.humblebundle.com/home/library").then(r => {done(!r.redirected)})
'''

def _humble_login_probe(session):
    # The library-page fetch once raced the page navigating and answered
    # "Document was unloaded", killing the whole run (Nov 2026). The probe is
    # retryable by nature: same page, same question, nothing sent.
    for attempt in (1, 2):
        try:
            return session.execute_async_script(is_logged_in)
        except WebDriverException as e:
            transient = "unloaded" in str(e).lower() or "timeout" in str(e).lower()
            if attempt == 2 or not transient:
                raise
            log(f"humble login probe transient failure ({type(e).__name__}: {str(e)[:120]}); retrying")
            time.sleep(5)

def verify_logins_session(session):
    # Returns [humble_status, steam_status]
    if type(session) is requests.Session:
        # Only an unambiguous 200 counts: Steam redirecting (301/302/303)
        # means logged out, and an error page does too.
        loggedin = (
            session.get(STEAM_KEYS_PAGE, allow_redirects=False, timeout=15).status_code
            == 200
        )
        return [False,loggedin]
    else:
        return [_humble_login_probe(session),False]

def do_login(driver,payload):
        auth,login_json = perform_post(driver,HUMBLE_LOGIN_API,payload)
        if auth not in (200,401):
            print(f"humblebundle.com has responded with an error (HTTP status code {auth}: {responses.get(auth, 'unknown status')}).")
            time.sleep(30)
            sys.exit()
        if not isinstance(login_json, dict):
            # humble_login's "errors" membership tests assume a dict; a 200
            # reply that is not JSON fails here, loudly, instead of TypeError.
            print(f"humblebundle.com sent a non-JSON login response (HTTP {auth}).")
            time.sleep(3)
            sys.exit(1)
        return auth,login_json

def humble_login(driver):
    cls()
    driver.get(HUMBLE_LOGIN_PAGE)

    # Attempt to use saved session. Humble's auth cookie lasts 90 days, so this
    # should normally succeed and no credentials are needed.
    has_auth, remaining = saved_auth_cookie_state(".humblecookies")
    if has_auth and remaining < 0:
        print(f"Saved Humble session expired {abs(remaining) // 86400} days ago.")
        log("humble: stored auth cookie already expired")
    elif try_recover_cookies(".humblecookies", driver):
        # Load a page that requires a session, so the restored cookies are
        # actually applied before asking whether we are signed in.
        driver.get(HUMBLE_KEYS_PAGE)
        if verify_logins_session(driver)[0]:
            days = remaining // 86400 if remaining > 0 else None
            print("Reusing the saved Humble session"
                  + (f" (valid for another {days} days)." if days else "."))
            log("humble: saved session accepted")
            # Re-save so a rotated or extended cookie is kept for next time.
            export_cookies(".humblecookies", driver)
            return True
        print("The saved Humble session was rejected; signing in again.")
        log("humble: saved session rejected by Humble")
        driver.get(HUMBLE_LOGIN_PAGE)

    # Saved session didn't work
    while True:
        username = input("Humble Email: ")
        password = pwinput()

        payload = {
            "access_token": "",
            "access_token_provider_id": "",
            "goto": "/",
            "qs": "",
            "username": username,
            "password": password,
        }

        auth, login_json = do_login(driver, payload)

        if "errors" in login_json and "username" in login_json["errors"]:
            # Unknown email OR mismatched password
            print(login_json["errors"]["username"][0])
            continue

        while "humble_guard_required" in login_json or "two_factor_required" in login_json:
            # There may be differences for Humble's SMS 2FA, haven't tested.
            if "humble_guard_required" in login_json:
                humble_guard_code = input("Please enter the Humble security code: ")
                payload["guard"] = humble_guard_code.upper()
                # Humble security codes are case-sensitive via API, but luckily it's all uppercase!
                auth, login_json = do_login(driver, payload)

                if (
                    "user_terms_opt_in_data" in login_json
                    and login_json["user_terms_opt_in_data"]["needs_to_opt_in"]
                ):
                    # Nope, not messing with this.
                    print(
                        "There's been an update to the TOS, please sign in to Humble on your browser."
                    )
                    sys.exit(1)
            elif (
                "two_factor_required" in login_json and
                "errors" in login_json and
                "authy-input" in login_json["errors"]
            ):
                code = input("Please enter 2FA code: ")
                payload["code"] = code
                auth, login_json = do_login(driver, payload)
            elif "errors" in login_json:
                print("Unexpected login error detected.")
                print(login_json["errors"])
                sys.exit(1)

            if auth == 200:
                break

        export_cookies(".humblecookies", driver)
        return True


def steam_login():
    # Sign into Steam web

    # Attempt to use saved session
    r = requests.Session()
    if try_recover_cookies(".steamcookies", r) and verify_logins_session(r)[1]:
        return r

    # Saved state doesn't work, prompt user to sign in.
    try:
        s_username = input("Steam Username: ")
    except EOFError:
        # Scheduled runs have no stdin, and the auth-refusal patch only covers
        # real API answers; exit cleanly instead of a bare traceback.
        print("No stdin available to sign in, and the saved Steam session was rejected.")
        log("steam_login: cannot prompt for a username (stdin closed)")
        sys.exit(1)
    user = wa.WebAuth(s_username)
    # Network failures during the auth handshake (Steam 5xx, connection drops)
    # are transient; credential refusals surface as WebAuthException above and
    # must NOT be retried.
    session = None
    for attempt in (1, 2, 3):
        try:
            session = user.cli_login()
            break
        except wa.WebAuthException as e:
            print("")
            print(f"Could not sign in to Steam: {e}")
            log(f"steam login refused: {e}")
            sys.exit(1)
        except requests.RequestException as e:
            log(f"steam login attempt {attempt}: network hiccup {type(e).__name__}: {e}")
            print(f"Steam sign-in hit a network error ({type(e).__name__}); retrying in {10 * attempt}s ({attempt}/3).")
            time.sleep(10 * attempt)
    if session is None:
        print("Steam sign-in failed after 3 network retries.")
        log("steam login: gave up after 3 network retries")
        sys.exit(1)
    export_cookies(".steamcookies", session)
    return session


def redeem_humble_key(sess, tpk):
    # Keys need to be 'redeemed' on Humble first before the Humble API gives the user a Steam key.
    # This triggers that for a given Humble key entry
    payload = {"keytype": tpk["machine_name"], "key": tpk["gamekey"], "keyindex": tpk["keyindex"]}
    try:
        status, respjson = perform_post(sess, HUMBLE_REDEEM_API, payload)
    except SeleniumPostError as e:
        # A failed POST used to abort the whole run with a script-timeout
        # traceback; it now fails exactly this key and redemption continues.
        print("Error redeeming key on Humble for " + key_title(tpk))
        print(f"  {e}")
        log(f"redeem_humble_key {key_title(tpk)}: {e}")
        return ""

    if status != 200 or not isinstance(respjson, dict) or not respjson.get("success"):
        # respjson is None for non-JSON replies; the dict guard keeps this a
        # readable failure instead of a KeyError.
        print("Error redeeming key on Humble for " + key_title(tpk))
        if isinstance(respjson, dict) and "error_msg" in respjson:
            print(respjson["error_msg"])
        else:
            print(f"  HTTP {status}" + ("" if isinstance(respjson, dict) else " (non-JSON body)"))
        log(f"redeem_humble_key {key_title(tpk)}: HTTP {status}, body={str(respjson)[:200]}")
        return ""
    try:
        return respjson["key"]
    except:
        return respjson


def get_month_data(humble_session,month):
    # No real API for this, seems to just be served on the webpage.
    if type(humble_session) is not requests.Session:
        raise Exception("get_month_data needs a configured requests session")
    r = humble_session.get(
        HUMBLE_SUB_PAGE + month["product"]["choice_url"],
        timeout=30,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    )

    data_indicator = '<script id="webpack-monthly-product-data" type="application/json">'
    if data_indicator not in r.text:
        # A logged-out or Cloudflare-challenged page lacks the data block;
        # the old split() crashed with a bare IndexError.
        raise Exception(
            f"month page (HTTP {r.status_code}) did not contain the choice data "
            "block -- the chooser session probably lapsed"
        )
    jsondata = json.loads(r.text.split(data_indicator)[1].split("</script>")[0].strip())
    return jsondata["contentChoiceOptions"]


def get_choices(humble_session,order_details):
    months = [
        month for month in order_details 
        if "choice_url" in month["product"] 
    ]

    # Oldest to Newest order
    months = sorted(months,key=lambda m: m["created"])
    request_session = requests.Session()
    for cookie in humble_session.get_cookies():
        # convert cookies to requests
        request_session.cookies.set(cookie['name'],cookie['value'],domain=cookie['domain'].replace('www.',''),path=cookie['path'])

    for month in months:
        if month["choices_remaining"] > 0 or month["product"].get("is_subs_v3_product",False): # subs v3 products don't advertise choices, need to get them exhaustively
            chosen_games = set(find_dict_keys(month["tpkd_dict"],"machine_name"))

            month["choice_data"] = get_month_data(request_session,month)
            if not month["choice_data"].get('canRedeemGames',True):
                month["available_choices"] = []
                continue

            v3 = not month["choice_data"].get("usesChoices",True)
            
            # Needed for choosing
            if v3:
                identifier = "initial"
                choice_options = month["choice_data"]["contentChoiceData"]["game_data"]
            else:
                identifier = "initial" if "initial" in month["choice_data"]["contentChoiceData"] else "initial-classic"
            
                if identifier not in month["choice_data"]["contentChoiceData"]:
                    for key in month["choice_data"]["contentChoiceData"].keys():
                        if "content_choices" in month["choice_data"]["contentChoiceData"][key]:
                            identifier = key

                choice_options = month["choice_data"]["contentChoiceData"][identifier]["content_choices"]

            # Exclude games that have already been chosen:
            month["available_choices"] = [
                    game[1]
                    for game in choice_options.items()
                    if set(find_dict_keys(game[1],"machine_name")).isdisjoint(chosen_games)
            ]
            
            month["parent_identifier"] = identifier
            if len(month["available_choices"]):
                yield month


def _redeem_steam(session, key, quiet=False):
    # Based on https://gist.github.com/snipplets/2156576c2754f8a4c9b43ccb674d5a5d
    #
    # Returns the purchase_result_details code on a real reply (0 = success),
    # or -1 when Steam did not answer with JSON at all: a dead web session, a
    # login redirect, or a network failure. -1 must not be confused with 53
    # (rate limited) -- waiting out 53 is correct, waiting out -1 is not,
    # every retry fails identically.
    if key == "":
        return 0
    cookies = session.cookies.get_dict()
    session_id = cookies.get("sessionid")
    if not session_id:
        print("Error: Steam sessionid cookie missing. Sign in again.")
        return -1
    try:
        r = session.post(
            STEAM_REDEEM_API,
            data={"product_key": key, "sessionid": session_id},
            timeout=STEAM_REDEEM_TIMEOUT,
        )
        blob = r.json()
    except requests.Timeout:
        # A timeout is not proof the key was not processed: Steam may have
        # accepted it and just never answered. Returning -2 stops the run and
        # leaves THIS key unrecorded so a later run re-asks (the next answer
        # then reflects whatever Steam actually did with it).
        print(f"Steam accepted the activation request but did not answer within {STEAM_REDEEM_TIMEOUT[1]}s.")
        log("steam activation timeout (no body within deadline)")
        return -2
    except ValueError as e:
        if not quiet:
            print(f"Error: Steam activation returned a non-JSON response: {e}")
        return -1

    if blob.get("success") == 1:
        for item in blob.get("purchase_receipt_info", {}).get("line_items", []):
            print("Redeemed " + item.get("line_item_description", "the product"))
        return 0
    else:
        error_code = blob.get("purchase_result_details")
        if error_code is None:
            # Sometimes purchase_result_details isn't there for some reason, try alt method
            receipt = blob.get("purchase_receipt_info")
            if receipt is not None:
                error_code = receipt.get("result_detail")
        error_code = error_code or 53

        if error_code == 14:
            error_message = (
                "The product code you've entered is not valid. Please double check to see if you've "
                "mistyped your key. I, L, and 1 can look alike, as can V and Y, and 0 and O. "
            )
        elif error_code == 15:
            error_message = (
                "The product code you've entered has already been activated by a different Steam account. "
                "This code cannot be used again. Please contact the retailer or online seller where the "
                "code was purchased for assistance. "
            )
        elif error_code == 53:
            error_message = (
                "There have been too many recent activation attempts from this account or Internet "
                "address. Please wait and try your product code again later. "
            )
        elif error_code == 13:
            error_message = (
                "Sorry, but this product is not available for purchase in this country. Your product key "
                "has not been redeemed. "
            )
        elif error_code == 9:
            error_message = (
                "This Steam account already owns the product(s) contained in this offer. To access them, "
                "visit your library in the Steam client. "
            )
        elif error_code == 24:
            error_message = (
                "The product code you've entered requires ownership of another product before "
                "activation.\n\nIf you are trying to activate an expansion pack or downloadable content, "
                "please first activate the original game, then activate this additional content. "
            )
        elif error_code == 36:
            error_message = (
                "The product code you have entered requires that you first play this game on the "
                "PlayStation®3 system before it can be registered.\n\nPlease:\n\n- Start this game on "
                "your PlayStation®3 system\n\n- Link your Steam account to your PlayStation®3 Network "
                "account\n\n- Connect to Steam while playing this game on the PlayStation®3 system\n\n- "
                "Register this product code through Steam. "
            )
        elif error_code == 50:
            error_message = (
                "The code you have entered is from a Steam Gift Card or Steam Wallet Code. Browse here: "
                "https://store.steampowered.com/account/redeemwalletcode to redeem it. "
            )
        else:
            error_message = (
                "An unexpected error has occurred.  Your product code has not been redeemed.  Please wait "
                "30 minutes and try redeeming the code again.  If the problem persists, please contact <a "
                'href="https://help.steampowered.com/en/wizard/HelpWithCDKey">Steam Support</a> for '
                "further assistance. "
            )
        if error_code != 53 or not quiet:
            print(error_message)
        return error_code


# write_key writes through _open_output_file so close_output_files() actually
# closes these; it previously kept a second, separate dict.


def write_key(code, key):
    filename = "redeemed.csv"
    if code == 15 or code == 9:
        filename = "already_owned.csv"
    elif code != 0:
        filename = "errored.csv"

    handle = _open_output_file(filename, newline="")
    writer = csv.writer(handle)
    gamekey = key.get("gamekey")
    human_name = key_title(key)
    redeemed_key_val = key.get("redeemed_key_val")
    # keyindex identifies one game within its order; a gamekey covers the whole
    # order. Appended last so files from earlier versions still parse.
    writer.writerow([gamekey, human_name, redeemed_key_val, key.get("keyindex")])
    handle.flush()
    log(f"key result: code={code} file={filename} name={human_name!r}")


def read_recorded_history():
    """(values, entries, errored_names) recorded by earlier runs.

    One scan of errored/already_owned/redeemed.csv shared by the auto-redeem
    filter and --reveal-choice. errored.csv ALSO keeps the raw recorded titles:
    legacy 3-column rows carry no key values and no keyindex, so entry matching
    never saw them and dead products burned redeem attempts on every run.
    """
    seen_key_values = set()
    seen_entries = set()
    seen_errored_names = set()
    for filter_file in ("errored.csv", "already_owned.csv", "redeemed.csv"):
        try:
            with open(filter_file, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.reader(f):
                    if not row or row[0].strip() == "gamekey":
                        continue
                    if len(row) > 2 and row[2].strip():
                        seen_key_values.add(row[2].strip())
                    if len(row) > 3 and row[3].strip():
                        seen_entries.add((row[0].strip(), row[3].strip()))
                    if filter_file == "errored.csv" and len(row) > 1 and row[1].strip():
                        seen_errored_names.add(row[1].strip().lower())
        except FileNotFoundError:
            pass
    return seen_key_values, seen_entries, seen_errored_names


def prompt_skipped(skipped_games):
    user_filtered = []
    with open("skipped.txt", "w", encoding="utf-8-sig") as file:
        for skipped_game in skipped_games.keys():
            file.write(skipped_game + "\n")

    print(
        f"Inside skipped.txt is a list of {len(skipped_games)} games that we think you already own, but aren't "
        f"completely sure "
    )
    try:
        input(
            "Feel free to REMOVE from that list any games that you would like to try anyways, and when done press "
            "Enter to confirm. "
        )
    except SyntaxError:
        pass
    if os.path.exists("skipped.txt"):
        with open("skipped.txt", "r", encoding="utf-8-sig") as file:
            user_filtered = [line.strip() for line in file]
        os.remove("skipped.txt")
    # Choose only the games that appear to be missing from user's skipped.txt file
    user_requested = [
        skip_game
        for skip_name, skip_game in skipped_games.items()
        if skip_name not in user_filtered
    ]
    return user_requested


def prompt_yes_no(question, default=False):
    # A scheduled run has no stdin: an EOFError here used to kill the whole
    # run (the Oct 2026 failure). Answering with the safe default keeps it
    # alive; callers below default to False, so "no" is always the fallback
    # and a declined plan simply stays in the pool for the next run.
    ans = None
    answers = ["y","n"]
    while ans not in answers:
        prompt = f"{question} [{'/'.join(answers)}] "

        try:
            ans = input(prompt).strip().lower()
        except EOFError:
            print(f"\n{prompt}no input (stdin closed) -- using default: {'y' if default else 'n'}")
            log("prompt got EOF; using the default answer")
            ans = "y" if default else "n"
        if ans not in answers:
            print(f"{ans} is not a valid answer")
            continue
        else:
            return True if ans == "y" else False

def load_steam_api_config():
    """(key, steamid64-or-None) from steam_api_key.txt.

    Line 1: the Web API key (as before). Optional line 2: your 17-digit
    SteamID64 -- a bare id or a full profile URL both work. With the id
    present, ownership is read through IPlayerService/GetOwnedGames with no
    signed-in session at all; lines starting with '#' are ignored.
    """
    if not os.path.exists(STEAM_API_KEY_FILE):
        return None, None
    try:
        # utf-8-sig transparently strips a BOM if a text editor (Notepad)
        # saved the file as "UTF-8 with BOM"; otherwise the key line would
        # carry an invisible \ufeff and every Steam API call would 403.
        with open(STEAM_API_KEY_FILE, "r", encoding="utf-8-sig") as f:
            lines = [ln.strip() for ln in f.read().splitlines()]
    except OSError:
        print(f"Warning: couldn't read {STEAM_API_KEY_FILE}; falling back to session-based ownership.")
        return None, None
    lines = [ln for ln in lines if ln and not ln.startswith("#")]
    key = lines[0] if lines else None
    steamid = None
    for extra in lines[1:]:
        match = re.search(r"7656\d{13}", extra)
        if match:
            steamid = match.group(0)
            break
    return key or None, steamid


def fetch_owned_via_webapi(api_key, steamid):
    """Owned games via IPlayerService/GetOwnedGames -- key-only, no session.

    Returns (owned_app_ids, owned_app_details) or None to fall back to the
    session-based path. GetOwnedGames includes store-delisted apps, so this
    also outdates the delisted-names ladder when it succeeds.
    """
    params = {
        "key": api_key,
        "steamid": steamid,
        "include_appinfo": 1,
        "include_played_free_games": 1,
        # v1 omits apps Steam considers "unvetted" unless this is false
        # (verified in the field: owned games missing from the default
        # response, present with it). The session path sees those apps, so
        # the key-only path must too -- otherwise owned keys would read as
        # not-owned and be attempted against the ~10/hr failure quota.
        "skip_unvetted_apps": "false",
    }
    body = steam_json(
        requests, STEAM_OWNEDGAMES_API, "your owned games (Web API)",
        params=params, timeout=60,
    )
    if not isinstance(body, dict):
        # A JSON array or scalar here is never a successful GetOwnedGames
        # payload; treat it like any other unusable response.
        log(f"GetOwnedGames returned non-dict body: {str(body)[:200]}")
        return None
    response = body.get("response", {})
    if response.get("game_count") == 0:
        # An empty owned library is never valid for this tool (a key/steamid
        # mismatch produces exactly this shape). Returning an empty set would
        # make verify call everything unowned and redeem attempt everything;
        # let the caller fall back to the authenticated path instead.
        print("The Web API reports zero owned games -- treating as unusable and")
        print("falling back to the signed-in path (a wrong SteamID64 also reads as 0).")
        log("GetOwnedGames game_count=0; refusing to treat as an owned set")
        return None
    games = response.get("games")
    if not games:
        print("The Web API did not return your owned games; falling back to the signed-in path.")
        print("(Check that the SteamID64 in steam_api_key.txt belongs to the key's account.)")
        log(f"GetOwnedGames unusable: response={str(response)[:200]}")
        return None
    owned_app_ids = set()
    owned_app_details = {}
    for game in games:
        if not isinstance(game, dict) or game.get("appid") is None:
            continue
        owned_app_ids.add(game["appid"])
        name = game.get("name")
        if name:
            owned_app_details[game["appid"]] = name
    print(f"Ownership read through the Web API key: {len(owned_app_ids)} games, no sign-in session needed.")
    log(f"webapi ownership: {len(owned_app_ids)} ids, {len(owned_app_details)} named")
    return owned_app_ids, owned_app_details


def steam_json(steam_session, url, what, **kwargs):
    # Steam hands back HTML error pages and empty bodies often enough that a bare
    # .json() turns every hiccup into an unreadable JSONDecodeError traceback.
    # Requests' default timeout is infinite; a wedged server would hang the
    # whole run, so every GET gets a deadline unless the caller supplies one.
    kwargs.setdefault("timeout", STEAM_API_TIMEOUT)
    try:
        resp = steam_session.get(url, **kwargs)
    except requests.RequestException as e:
        print(f"Error: request for {what} failed: {e}")
        return None
    try:
        return resp.json()
    except ValueError:
        # One free retry on a bad body: the empty/HTML reply is a one-off, and
        # a GET retried seconds later is safe. Callers doing writes never come
        # through here.
        log(f"{what}: non-JSON body (HTTP {resp.status_code}); retrying once")
        time.sleep(5)
        try:
            resp = steam_session.get(url, **kwargs)
        except requests.RequestException as e:
            print(f"Error: retry for {what} failed: {e}")
            return None
        try:
            return resp.json()
        except ValueError:
            preview = " ".join(resp.text[:200].split())
            print(f"Error: {what} was not JSON (HTTP {resp.status_code}). Body: {preview}")
            return None


# The full catalogue (appid -> store name) from the last catalogue fetch. The
# redeem/verify/export paths reuse it to resolve titles Humble ships without a
# steam_app_id -- exactly the keys a dead lookup cannot see.
_STEAM_CATALOG_CACHE = {}

# On-disk mirror of the catalogue, so one Steam hiccup (the empty-body replies
# that killed early runs) can no longer blind the store-name ownership gate
# for a whole run.
CATALOG_CACHE_FILE = "steam_catalog_cache.json"
CATALOG_CACHE_MIN_APPS = 200000


def load_catalog_cache():
    """(appid -> name, age seconds) from the last good on-disk catalogue."""
    try:
        age = max(0, int(time.time() - os.path.getmtime(CATALOG_CACHE_FILE)))
    except OSError:
        return None, 0
    try:
        with open(CATALOG_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        log(f"{CATALOG_CACHE_FILE} unreadable: {e}")
        return None, 0
    if not isinstance(data, dict) or len(data) < CATALOG_CACHE_MIN_APPS:
        log(f"{CATALOG_CACHE_FILE} unusable ({len(data) if isinstance(data, dict) else type(data).__name__} entries)")
        return None, 0
    # json round-trips integer dict keys as strings, and the ownership gate
    # compares against integer app ids, so coerce back on the way in.
    return {int(k): v for k, v in data.items() if str(k).isdigit()}, age


def last_steam_catalog():
    """The catalogue from the most recent fetch, as appid -> store name."""
    return _STEAM_CATALOG_CACHE


def build_catalog_name_index():
    """One-time normalized-store-name -> appid map over the fetched catalogue."""
    index = {}
    for catalog_appid, catalog_name in _STEAM_CATALOG_CACHE.items():
        normalized_name = normalize_title(catalog_name)
        if normalized_name and normalized_name not in index:
            index[normalized_name] = catalog_appid
        # Bilingual store titles ("STRIDER / ストライダー飛竜"): the part before
        # the slash is the western title, so index it as an alias too -- but
        # only when the tail is a non-ASCII localization, not a second product
        # name sharing the entry.
        parts = re.split(r"\s*/\s*", str(catalog_name).strip())
        if len(parts) > 1 and any(ord(c) > 127 for c in parts[-1]):
            head = normalize_title(parts[0])
            if head and head not in index:
                index[head] = catalog_appid
    return index


def catalogue_owned_appid(catalog_names, title, owned_app_ids):
    """The catalogue appid for `title`, but only when it is already owned.

    Exact normalized store-name lookup only: fuzzy guessing here would skip
    keys the user genuinely lacks, and every skipped key is a real redemption
    lost. The caller is responsible for only consulting this when Humble
    supplied no steam_app_id of its own.
    """
    if not catalog_names:
        return None
    candidate = catalog_names.get(normalize_title(title))
    if candidate is not None and candidate in owned_app_ids:
        return candidate
    return None


def fetch_steam_catalog(steam_session, api_key):
    # Paginated full catalogue via IStoreService/GetAppList. Returns appid -> name.
    params = {
        "key": api_key,
        "max_results": 50000,
        "last_appid": 0,
        "include_games": 1,
        "include_dlc": 1,
        "include_software": 1,
        "include_hardware": 1,
    }

    print("Fetching the Steam catalogue (this takes a few moments)...")
    catalog = {}
    incomplete = False
    while True:
        body = steam_json(steam_session, STEAM_APP_LIST_API, "the Steam app list", params=params)
        if body is None:
            incomplete = True
            break

        response = body.get("response", {})
        page = response.get("apps", [])
        catalog.update({
            app["appid"]: app["name"]
            for app in page
            if isinstance(app, dict) and app.get("appid") is not None and app.get("name")
        })

        if not page or not response.get("have_more_results"):
            break
        params["last_appid"] = response.get("last_appid", params["last_appid"])

    print(f"Fetched {len(catalog)} apps from the Steam catalogue" + (" (incomplete)." if incomplete else "."))
    log(f"catalogue fetched: {len(catalog)} apps" + (" (incomplete)" if incomplete else ""))
    _STEAM_CATALOG_CACHE.clear()
    _STEAM_CATALOG_CACHE.update(catalog)
    if not incomplete and len(catalog) >= CATALOG_CACHE_MIN_APPS:
        try:
            with open(CATALOG_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(catalog, f)
            log(f"catalogue cached to {CATALOG_CACHE_FILE}")
        except OSError as e:
            log(f"could not write {CATALOG_CACHE_FILE}: {e}")

    if len(catalog) < CATALOG_CACHE_MIN_APPS:
        # The fetch never produced a usable catalogue: fall back to the last
        # good on-disk copy. A partial catalogue still fills the in-memory
        # cache above (exact app-id matching is unaffected), so only a
        # (near-)empty result falls back here.
        cached, age = load_catalog_cache()
        if cached:
            print(f"Using the on-disk catalogue from {age // 86400}d ago ({len(cached)} apps); rerun for a fresh one.")
            log(f"catalogue fetch incomplete; on-disk fallback: {len(cached)} apps, age {age}s")
            _STEAM_CATALOG_CACHE.clear()
            _STEAM_CATALOG_CACHE.update(cached)
            return cached
        print("Could not fetch the Steam catalogue; falling back to per-title lookups.")
        print(f"If your key is wrong or expired, fix or delete {STEAM_API_KEY_FILE}.")
        log("catalogue fetch failed with no usable on-disk cache")
        return None
    return catalog


def fetch_app_names_bulk(api_key, app_ids):
    """Resolve app ids to names via ICommunityService/GetApps.

    The catalogue endpoint omits store-delisted apps, which for a large library
    is around a thousand of them. This one takes app ids directly and answers in
    bulk, so the whole gap costs a handful of requests instead of one throttled
    request per app.
    """
    names = {}
    remaining = list(app_ids)
    if not remaining or not api_key:
        return names

    print(f"Resolving {len(remaining)} app names Steam's catalogue omits...")
    batches = range(0, len(remaining), GETAPPS_BATCH)
    for start in batches:
        batch = remaining[start:start + GETAPPS_BATCH]
        params = {"key": api_key}
        for i, appid in enumerate(batch):
            params[f"appids[{i}]"] = appid

        body = steam_json(
            requests, STEAM_GETAPPS_API, "the Steam app-name lookup",
            params=params, timeout=60,
        )
        if body is None:
            log(f"GetApps: batch at {start} failed; keeping {len(names)} resolved so far")
            break

        for app in body.get("response", {}).get("apps", []) or []:
            name = app.get("name")
            appid = app.get("appid")
            if name and appid is not None:
                names[appid] = name

        time.sleep(GETAPPS_DELAY)

    log(f"GetApps: resolved {len(names)} of {len(app_ids)} missing names")
    return names

def fetch_app_names(steam_session, app_ids):
    """Best-effort names for owned apps the catalogue omits (store-delisted ones).

    store/api/appdetails is one request per app and throttled hard -- a few hundred
    rapid calls earn a 403 for the whole IP, which then also blocks the title search
    the key-less path depends on. These names only sharpen title matching, so this
    stays small, paces itself, and gives up quietly rather than stalling the run.
    """
    if not app_ids:
        return {}

    if len(app_ids) > APPDETAILS_MAX_LOOKUPS:
        message = (
            f"{len(app_ids)} owned apps are missing from the Steam catalogue "
            f"(usually store-delisted). Skipping per-app name lookups: more than "
            f"{APPDETAILS_MAX_LOOKUPS} would get this IP throttled. Exact app-id "
            f"matching is unaffected."
        )
        print(message)
        log(message)
        return {}

    names = {}
    for appid in app_ids:
        try:
            resp = steam_session.get(
                STEAM_APP_DETAILS_API, params={"appids": appid}, timeout=20
            )
        except requests.RequestException as e:
            log(f"appdetails {appid}: request failed: {e}")
            continue

        if resp.status_code in (403, 429):
            message = (
                f"Steam is throttling app-detail lookups (HTTP {resp.status_code}); "
                f"resolved {len(names)} of {len(app_ids)} names before stopping."
            )
            print(message)
            log(message)
            break

        try:
            body = resp.json()
        except ValueError:
            log(f"appdetails {appid}: non-JSON response (HTTP {resp.status_code})")
            continue

        # appdetails answers a bare `null` for some app ids, so body itself can be
        # None. Indexing it directly is what raised
        # "'NoneType' object has no attribute 'get'" mid-run.
        entry = (body or {}).get(str(appid)) or {}
        name = (entry.get("data") or {}).get("name") if entry.get("success") else None
        if name:
            names[appid] = name

        time.sleep(APPDETAILS_DELAY)

    log(f"appdetails: resolved {len(names)} of {len(app_ids)} missing names")
    return names


def search_owned_candidates(steam_session, game_name, owned_app_ids, cache):
    """Key-less ownership lookup: ask Steam's search for this title, keep what we own.

    Returns appid -> name for matching apps the user already owns, in the same shape
    the full catalogue would have given, so classify_ownership works unchanged.
    """
    term = game_name.strip()
    if term in cache:
        return cache[term]

    if cache:
        time.sleep(0.2)  # hundreds of titles in a run; don't get the IP throttled

    results = steam_json(
        steam_session,
        STEAM_APP_SEARCH_API + requests.utils.quote(term, safe=""),
        f'the Steam search for "{term}"',
        timeout=20,
    )

    candidates = {}
    for app in results or []:
        try:
            appid = int(app["appid"])
        except (KeyError, TypeError, ValueError):
            continue
        if appid in owned_app_ids:
            candidates[appid] = app.get("name", "")

    cache[term] = candidates
    return candidates


def build_humble_name_map(humble_keys):
    """appid -> name straight from Humble's own order data.

    Steam's catalogue and ICommunityService/GetApps both drop store-delisted
    apps, and store/api/appdetails answers success:false for them (verified
    live), so some owned apps are otherwise nameless. Humble still knows what
    the user bought them as. Exact app-id matching was never affected (the ids
    sit in rgOwnedApps); this restores name-based matching for those apps too.
    """
    name_by_appid = {}
    for key in humble_keys if isinstance(humble_keys, list) else []:
        if not isinstance(key, dict):
            continue
        appid = key.get("steam_app_id")
        if appid is None:
            continue
        name = key.get("human_name") or key_title(key)
        if name and not str(name).startswith("<unnamed"):
            name_by_appid.setdefault(appid, name)
    return name_by_appid


HUB_NAME_RE = re.compile(r"<title>\s*Steam Community ::\s*(.*?)\s*</title>", re.S)
HUB_MAX_LOOKUPS = 200
HUB_DELAY = 0.5


def fetch_names_from_hubs(app_ids):
    """Best-effort names for store-delisted apps from their community hubs.

    A hub page's <title> reads "Steam Community :: <name>" and frequently still
    exists after the store delists the game, often with a "(Retired)" tail.
    Pages without a hub answer the generic site title and are skipped.
    """
    if not app_ids:
        return {}
    if len(app_ids) > HUB_MAX_LOOKUPS:
        message = (
            f"{len(app_ids)} owned apps lack a catalogue/GetApps entry; hub name "
            f"lookups skipped: more than {HUB_MAX_LOOKUPS} would risk throttling."
        )
        print(message)
        log(message)
        return {}

    names = {}
    for appid in app_ids:
        try:
            resp = requests.get(
                f"https://steamcommunity.com/app/{appid}", timeout=20
            )
        except requests.RequestException as e:
            log(f"hub {appid}: request failed: {e}")
            continue
        if resp.status_code in (403, 429):
            message = (
                f"Steam is throttling community-hub lookups (HTTP {resp.status_code}); "
                f"resolved {len(names)} of {len(app_ids)} before stopping."
            )
            print(message)
            log(message)
            break
        match = HUB_NAME_RE.search(resp.text)
        if match:
            name = html.unescape(match.group(1)).strip()
            name = re.sub(r"\s*\((?:Retired|retired)\)\s*$", "", name).strip()
            if name:
                names[appid] = name
        time.sleep(HUB_DELAY)

    log(f"hubs: resolved {len(names)} of {len(app_ids)} delisted-name lookups")
    return names


def get_owned_apps(steam_session, humble_name_by_appid=None):
    """Return (owned_app_ids, owned_app_details).

    With a Web API key + SteamID64 in steam_api_key.txt everything comes from
    IPlayerService -- no signed-in session is touched, and steam_session may be
    None. Every other path needs it. owned_app_details is the appid -> name map
    for everything owned, or None when callers must fall back to per-title
    searches. The full store catalogue (fetch_steam_catalog) is fetched in the
    same pass when the API key allows it and left in _STEAM_CATALOG_CACHE for
    the attempt gate.
    """
    api_key, steamid = load_steam_api_config()
    if api_key and steamid:
        webapi = fetch_owned_via_webapi(api_key, steamid)
        if webapi is not None:
            # The catalogue still resolves titles Humble ships with no
            # steam_app_id; without it the attempt gate has nothing to consult.
            if api_key and not _STEAM_CATALOG_CACHE:
                fetch_steam_catalog(steam_session or requests.Session(), api_key)
            return webapi

    if steam_session is None:
        print("Ownership cannot be read: no Web API key + SteamID64 in steam_api_key.txt")
        print("and no signed-in Steam session. Add the key with your SteamID64 on line 2,")
        print("or rerun so the tool can sign in.")
        log("get_owned_apps: no webapi pair and no session; aborting")
        sys.exit(1)

    owned_content = steam_json(steam_session, STEAM_USERDATA_API, "your Steam user data")
    # The key existing is not enough: an unauthenticated dynamicstore request
    # answers valid JSON with rgOwnedApps == []. Treating that as "owns
    # nothing" sends every owned key to redemption -- against a ~10-failures-
    # per-hour quota, that is a catastrophe. A truly empty library is valid
    # only alongside an empty key list at all, which this tool cannot have.
    if (
        not owned_content
        or "rgOwnedApps" not in owned_content
        or not owned_content["rgOwnedApps"]
    ):
        print("Could not read your owned Steam apps -- the ownership data came back EMPTY.")
        print("That means the stored Steam session is no longer signed in, even if it")
        print("looked healthy. Delete .steamcookies and rerun to sign in fresh, or put a")
        print("Web API key with your SteamID64 (line 2) into steam_api_key.txt to skip")
        print("the session entirely.")
        print("Stopping rather than attempting every key: Steam allows only ~10 failed")
        print("keys per hour, and keys you already own count as failures.")
        log("steam ownership data empty -- stored session likely dead; aborting")
        sys.exit(1)

    # Only app IDs: rgOwnedPackages holds package IDs, a different namespace from
    # the Steam app IDs Humble reports, so comparing against them is meaningless.
    owned_app_ids = set(owned_content["rgOwnedApps"])

    if not api_key:
        print("No Steam Web API key found; matching titles individually instead.")
        print("For faster matching, put a key from https://steamcommunity.com/dev/apikey")
        print(f"into {STEAM_API_KEY_FILE}.")
        return owned_app_ids, None

    catalog = fetch_steam_catalog(steam_session, api_key)
    if catalog is None:
        return owned_app_ids, None

    owned_app_details = {
        appid: catalog[appid] for appid in owned_app_ids if appid in catalog
    }

    missing = [appid for appid in owned_app_ids if appid not in catalog]
    if missing:
        # Bulk lookup by app id first; it covers delisted apps the catalogue
        # drops and costs a handful of requests.
        resolved = fetch_app_names_bulk(api_key, missing)
        owned_app_details.update(resolved)
        still_missing = [appid for appid in missing if appid not in resolved]
        if still_missing and humble_name_by_appid:
            from_humble = {
                appid: humble_name_by_appid[appid]
                for appid in still_missing if appid in humble_name_by_appid
            }
            if from_humble:
                print(f"Resolved {len(from_humble)} owned apps by name from your Humble library.")
                owned_app_details.update(from_humble)
                still_missing = [appid for appid in still_missing if appid not in from_humble]
        if still_missing:
            owned_app_details.update(fetch_names_from_hubs(still_missing))
            still_missing = [
                appid for appid in still_missing if appid not in owned_app_details
            ]
        if still_missing:
            owned_app_details.update(fetch_app_names(steam_session, still_missing))

    unresolved = len(owned_app_ids) - len(owned_app_details)
    if unresolved:
        print(f"Warning: couldn't resolve names for {unresolved} of your owned apps.")
    log(
        f"ownership data: {len(owned_app_ids)} owned app ids, "
        f"{len(owned_app_details)} with names, {unresolved} unresolved"
    )

    return owned_app_ids, owned_app_details

# Ownership verdicts. Precision matters more than recall here: a false "owned"
# silently drops a key the user does not have, while a false "not owned" costs one
# attempt against Steam's ~10-failures-per-hour limit and is recorded in
# already_owned.csv so later runs skip it.
OWNED = "owned"
UNCERTAIN = "uncertain"
NOT_OWNED = "not-owned"

AUTO_OWNED_SCORE = 95
NEAR_MISS_SCORE = 80
OWNERSHIP_REPORT = "ownership_report.csv"

# Qualifiers that denote the same game repackaged, so owning either side counts.
EDITION_QUALIFIERS = (
    "game of the year edition", "game of the year", "goty edition", "goty",
    "complete edition", "complete pack", "definitive edition", "deluxe edition",
    "enhanced edition", "ultimate edition", "gold edition", "premium edition",
    "special edition", "anniversary edition", "remastered edition", "remastered",
    "redux", "directors cut", "the final cut", "legendary edition",
    # Seen as real misses against this library: Humble sells the edition, the
    # Steam entry already owned is the plain title (or the reverse).
    "collectors edition", "collector s edition", "masterpiece edition",
    "royal edition", "complete story", "standard edition", "extended edition",
    "digital deluxe edition", "digital deluxe", "collection", "anthology",
    "full version", "the complete edition", "season pass edition", "bundle",
)

STOREFRONT_NOISE = frozenset({"steam", "key", "keys"})

# Normalised once at import rather than per comparison.
EDITION_QUALIFIER_NORMS = tuple(
    " ".join(q.lower().replace("'", "").split()) for q in EDITION_QUALIFIERS
)

# Sequels are routinely written as roman numerals on one store and digits on the
# other. "i" is left out deliberately -- it collides with the pronoun.
ROMAN_NUMERALS = {
    "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
    "viii": "8", "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13",
}


def key_title(key):
    """Display name for a Humble entry.

    Entries found under "steam_app_id" do not all carry a "human_name" -- one
    without it raised KeyError partway through a 1900-key run -- so fall back
    through the other names Humble uses before giving up.
    """
    human_name = key.get("human_name")
    if human_name:
        return str(human_name)

    # The remaining fields are slugs, and Humble suffixes Steam ones with _steam
    # ("stardew_valley_steam"); left in place it defeats the title comparison.
    for field in ("machine_name", "display_item_machine_name"):
        value = key.get(field)
        if value:
            slug = str(value)
            if slug.endswith("_steam"):
                slug = slug[: -len("_steam")]
            return slug.replace("_", " ")
    gamekey = key.get("gamekey")
    appid = key.get("steam_app_id")
    return f"<unnamed key gamekey={gamekey} steam_app_id={appid}>"


def normalize_title(title):
    """Reduce a store title to a comparable form, keeping what distinguishes games."""
    if not title:
        return ""
    text = str(title)
    # Strip trademark glyphs before NFKD, which would expand U+2122 into "TM".
    text = re.sub(r"[™®©]", " ", text)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower()
    # "(Early Access)" is a Steam offer tag, not part of the game name: "GRAV
    # (Early Access)" and "GRAV" are the same entry on the Steam side.
    text = re.sub(r"\((?:[^)]*\b(?:steam|pc|key|early\s+access)\b[^)]*)\)", " ", text)
    text = text.replace("&", " and ")
    text = re.sub(r"[‐-―]", " ", text)
    text = re.sub(r"[^\w\s]", " ", text)
    tokens = [ROMAN_NUMERALS.get(t, t) for t in text.split()]

    # Humble tacks the storefront onto many titles ("Bastion Steam Key",
    # "Broken Sword: Director's Cut Steam key") where Steam's own name has no
    # such suffix. Applied to both sides, so a game genuinely ending in one of
    # these words still matches itself.
    while tokens and tokens[-1] in STOREFRONT_NOISE:
        tokens.pop()

    return " ".join(tokens).strip()


def sequel_number(normalized):
    """A trailing number, which is how sequels are marked: 'portal 2' -> '2'.

    'blackwell 1 legacy' returns None -- the 1 there indexes a series whose
    Steam titles ('The Blackwell Legacy') omit it entirely.
    """
    tokens = normalized.split()
    if tokens and tokens[-1].isdigit():
        return tokens[-1]
    return None


def sequel_mismatch(a, b):
    """True when two titles are different entries in a series.

    Ratios cannot see this: the difference is one short token, so "Portal" vs
    "Portal 2" scores 86 and "Dishonored" vs "Dishonored 2" scores 91.

    Only trailing numbers count, and only when they actually distinguish the
    two titles. An earlier version compared every numeric token anywhere in the
    string, which wrongly rejected "Blackwell 1: Legacy" against "The Blackwell
    Legacy" and "Ticket to Ride 1910 USA DLC" against "Ticket to Ride: USA 1910".
    """
    tokens_a, tokens_b = a.split(), b.split()
    num_a, num_b = sequel_number(a), sequel_number(b)

    if num_a and num_b:
        # "civilization 5" vs "civilization 6"
        return num_a != num_b
    # "portal 2" vs "portal": same title, one carries a sequel number.
    if num_a and " ".join(tokens_a[:-1]) == b:
        return True
    if num_b and " ".join(tokens_b[:-1]) == a:
        return True
    return False


class OwnershipIndex:
    """Owned titles, normalised once.

    classify_ownership runs per Humble key. Normalising every owned title inside
    that call meant thousands of redundant normalisations per key -- roughly
    400ms per key against a 2500-game library, or 12 minutes over a full run.
    Building this once drops exact matches to a dict lookup.
    """

    __slots__ = ("names", "by_norm", "entries")

    def __init__(self, owned_app_details):
        self.names = owned_app_details or {}
        self.by_norm = {}
        self.entries = []
        for appid, appname in self.names.items():
            norm = normalize_title(appname)
            if not norm:
                continue
            self.by_norm.setdefault(norm, appid)
            self.entries.append((norm, len(norm), appid))

    def __bool__(self):
        return bool(self.entries)


def build_ownership_index(owned_app_details):
    return OwnershipIndex(owned_app_details)


def classify_ownership(index, game, interactive=False):
    """Decide whether the user already owns this Humble title.

    Returns (verdict, confidence, appid).

    The original implementation scored candidates with fuzz.token_set_ratio,
    which returns 100 whenever one title merely contains the other. Every
    sequel, expansion and edition therefore looked like a match: "Arma 2" scored
    100 against "Arma 2: Operation Arrowhead", so the run stopped to ask about
    each one, and non-interactively a score of 38 still counted as owned.
    """
    if not isinstance(index, OwnershipIndex):
        # Convenience for callers holding a plain appid -> name mapping.
        index = OwnershipIndex(index)

    humble_norm = normalize_title(key_title(game))
    if not humble_norm or not index:
        return NOT_OWNED, 0, None

    # Exact title, then the same title with an edition qualifier on either side.
    # All dict lookups, so none of this touches the candidate list.
    appid = index.by_norm.get(humble_norm)
    if appid is not None:
        return OWNED, 100, appid

    for qualifier in EDITION_QUALIFIER_NORMS:
        appid = index.by_norm.get(f"{humble_norm} {qualifier}")
        if appid is not None:
            return OWNED, 100, appid
        suffix = " " + qualifier
        if humble_norm.endswith(suffix):
            appid = index.by_norm.get(humble_norm[: -len(suffix)])
            if appid is not None:
                return OWNED, 100, appid

    humble_len = len(humble_norm)
    near_misses = []
    for owned_norm, owned_len, appid in index.entries:
        if sequel_mismatch(humble_norm, owned_norm):
            continue
        # SequenceMatcher's ratio cannot exceed 2*min_len/(len_a+len_b), so skip
        # pairs that could never reach the band instead of scoring them.
        if 200 * min(humble_len, owned_len) < NEAR_MISS_SCORE * (humble_len + owned_len):
            continue
        score = fuzz.token_sort_ratio(owned_norm, humble_norm)
        if score >= NEAR_MISS_SCORE:
            near_misses.append((score, appid))

    if not near_misses:
        return NOT_OWNED, 0, None

    score, appid = max(near_misses, key=lambda match: match[0])
    if score >= AUTO_OWNED_SCORE:
        return OWNED, score, appid

    if interactive:
        cls()
        print(f'Humble key: "{key_title(game)}"')
        print("Similar games you already own on Steam:")
        for near_score, near_appid in sorted(near_misses, reverse=True):
            print(f"     {index.names.get(near_appid, near_appid)}: {near_score}")
        if prompt_yes_no("Do you already own this game?"):
            return OWNED, score, appid
        return NOT_OWNED, score, None

    return UNCERTAIN, score, appid


def write_ownership_report(rows):
    """Record every ownership decision, so skips can be reviewed after a run."""
    try:
        with open(OWNERSHIP_REPORT, "w", encoding="utf-8-sig") as f:
            f.write("verdict,humble_name,matched_steam_name,appid,confidence\n")
            for verdict, humble_name, steam_name, appid, score in rows:
                cells = [
                    verdict,
                    str(humble_name).replace(",", "."),
                    str(steam_name or "").replace(",", "."),
                    str(appid if appid is not None else ""),
                    str(score),
                ]
                f.write(",".join(cells) + "\n")
    except OSError as e:
        print(f"Warning: couldn't write {OWNERSHIP_REPORT}: {e}")


def redeem_steam_keys(humble_session, humble_keys):
    session = steam_login()

    print("Successfully signed in on Steam.")
    print("Getting your owned content to avoid attempting to register keys already owned...")

    # Query owned App IDs according to Steam
    owned_app_ids, owned_app_details = get_owned_apps(
        session, build_humble_name_map(humble_keys)
    )

    noted_keys = [key for key in humble_keys if key["steam_app_id"] not in owned_app_ids]
    skipped_games = {}
    unownedgames = []
    report_rows = []
    uncertain_games = []

    # Some Steam keys come back with no Steam AppID from Humble
    # So we do our best to look up from AppIDs (no packages, because can't find an API for it)

    search_cache = {}
    # Normalising the catalogue once instead of per key: with a 2500-game library
    # the per-key version cost ~400ms each, about 12 minutes over a full run.
    catalog_index = (
        build_ownership_index(owned_app_details) if owned_app_details is not None else None
    )
    catalog_names = build_catalog_name_index()
    catalogue_caught = 0

    for game in noted_keys:
        title = key_title(game)
        if owned_app_details is None:
            # No API key: look this one title up instead of scanning a full catalogue.
            candidates = search_owned_candidates(
                session, title, owned_app_ids, search_cache
            )
            index = build_ownership_index(candidates)
        else:
            candidates = owned_app_details
            index = catalog_index

        gate_appid = (
            catalogue_owned_appid(catalog_names, title, owned_app_ids)
            if (catalog_names and not game.get("steam_app_id"))
            else None
        )
        if gate_appid is not None:
            # Steam's own store catalogue names this entry and the account
            # already owns that app; Humble just shipped the key without its
            # id. Skipping costs no rate-limit quota, unlike learning it the
            # hard way from an "already owned" activation failure.
            verdict, score, appid = OWNED, 100, gate_appid
            matched_name = last_steam_catalog().get(gate_appid)
            catalogue_caught += 1
        else:
            verdict, score, appid = classify_ownership(index, game, INTERACTIVE_MATCHING)
            matched_name = candidates.get(appid) if appid is not None else None
        report_rows.append((verdict, title, matched_name, appid, score))

        if verdict == OWNED and appid is not None:
            skipped_games[title.strip()] = game
        else:
            # Uncertain titles are attempted: Steam is the authoritative check, and it
            # reports "already owned" into already_owned.csv for later runs to filter.
            if verdict == UNCERTAIN:
                uncertain_games.append(game)
            unownedgames.append(game)

    write_ownership_report(report_rows)
    if catalogue_caught:
        print(
            f"Catalogue name matching skipped {catalogue_caught} key(s) Steam already "
            "owns by store name -- no attempts spent on them."
        )
    log(
        f"ownership decisions: {len(skipped_games)} owned (skipped), "
        f"{len(uncertain_games)} uncertain (attempted), "
        f"{len(unownedgames)} to attempt of {len(noted_keys)} considered"
    )

    print(
        "Filtered out game keys that you already own on Steam; {} keys unowned.".format(
            len(unownedgames)
        )
    )
    if uncertain_games:
        print(
            f"{len(uncertain_games)} were close matches that could not be decided from the "
            f"title alone; attempting them. See {OWNERSHIP_REPORT}."
        )

    if len(skipped_games):
        if INTERACTIVE_MATCHING:
            # Skipped games uncertain to be owned by user. Let user choose
            unownedgames = unownedgames + prompt_skipped(skipped_games)
        else:
            print(
                f"Skipped {len(skipped_games)} keys matched to games you already own "
                f"(listed as '{OWNED}' in {OWNERSHIP_REPORT})."
            )
        print("{} keys will be attempted.".format(len(unownedgames)))

    # Confident non-matches first, close matches last. Steam treats an
    # already-owned key as a failed activation and allows only ~10 failures an
    # hour, so the quota should go to the keys most likely to actually redeem --
    # and a run stopped part way through will have spent it on those.
    uncertain_ids = {id(game) for game in uncertain_games}
    # Position lookups once instead of list.index inside the sort key, which
    # re-scans and dict-compares per comparison (O(n^2) over the library).
    order_index = {id(game): position for position, game in enumerate(humble_keys)}
    unownedgames = sorted(
        unownedgames,
        key=lambda g: (id(g) in uncertain_ids, order_index.get(id(g), 0)),
    )


    if unownedgames and "--yes" not in sys.argv:
        # The plan gate: show every intent BEFORE spending quota. "Already
        # owned" answers count as failures against Steam's ~10-per-hour
        # activation limit, so the user sees exactly what will be burned on.
        print("About to attempt redeeming these keys:")
        for planned in unownedgames:
            print(f"    - {key_title(planned)}")
        log(f"attempt plan presented: {len(unownedgames)} keys listed")
        reply = ""
        try:
            reply = input(
                f"Proceed with {len(unownedgames)} attempts? [y/N] (pass --yes to skip this prompt) "
            ).strip().lower()
        except EOFError:
            # Scheduled runs have no stdin; unattended means unattempted.
            # Re-run with --yes to hand the plan over without a console.
            log("attempt plan gate: stdin closed (EOF); treated as a decline")
            print("\nNo input available (stdin closed); treated as a decline. Pass --yes to proceed unattended.")
        if reply not in ("y", "yes"):
            print("No attempts made. These keys stay in the pool for the next run.")
            log("redeem_steam_keys: attempt plan declined; no attempts made")
            return

    attempted_any = False
    # Title/appid -> the answer a sibling key reached. Only ownership-relevant
    # verdicts transfer to later same-content keys; a sibling that merely
    # errored (bad key code, activation hiccup) says nothing about a different
    # key's content, and recording it as already-owned would lose a redemption.
    sibling_codes = {}

    for key in unownedgames:
        title = key_title(key)
        print(title)

        appid = key["steam_app_id"]
        sibling_code = None
        same_title_seen = title in sibling_codes
        same_appid_seen = appid != None and appid in sibling_codes
        if same_title_seen or same_appid_seen:
            sibling_code = sibling_codes.get(title)
            if sibling_code is None:
                sibling_code = sibling_codes.get(appid)

        if sibling_code is not None:
            if sibling_code in (0, 9, 15):
                # We've bumped into a repeat of content the account already
                # has: skip and record without a second attempt.
                write_key(9, key)
                continue
            # Fall through: the sibling errored, so this key gets judged on
            # its own activation answer.

        if title not in sibling_codes:
            sibling_codes[title] = None
        if appid != None and appid not in sibling_codes:
            sibling_codes[appid] = None

        if "redeemed_key_val" not in key:
            # This key is unredeemed via Humble, trigger redemption process.
            redeemed_key = redeem_humble_key(humble_session, key)
            key["redeemed_key_val"] = redeemed_key
            # Worth noting this will only persist for this loop -- does not get saved to unownedgames' obj

        if not valid_steam_key(key["redeemed_key_val"]):
            # Most likely humble gift link
            write_key(1, key)
            continue

        if attempted_any:
            # Spacing attempts does not raise Steam's hourly quota, but it does
            # avoid the harsher "too many recent activation attempts" lockout
            # that back-to-back requests trigger.
            time.sleep(REDEEM_DELAY)
        attempted_any = True

        code = _redeem_steam(session, key["redeemed_key_val"])
        if code == -1:
            # Session gone or endpoint refusing to answer: all later keys
            # fail the same way, so stop the run instead of grinding them.
            print("Steam did not answer the activation request with JSON (most likely the web session expired mid-run).")
            print("Stopping here. Keys redeemed so far are recorded; rerun later to continue.")
            log(f"redeem_steam_keys: non-retryable Steam response at {key_title(key)}; aborting run")
            sys.exit(1)
        if code == -2:
            # Connection accepted but no body within the deadline. Unlike -1
            # this DOES consume the attempt server-side possibly; the key
            # stays unrecorded, so a rerun re-asks and the next answer (0, 9,
            # or a real error) reflects what Steam actually did.
            print("Stopping here. This key was not recorded; rerun later to re-ask it.")
            log(f"redeem_steam_keys: activation timed out at {key_title(key)}; aborting run")
            sys.exit(1)
        animation = "|/-\\"
        seconds = 0
        while code == 53:
            """NOTE
            Steam seems to limit to about 50 keys/hr -- even if all 50 keys are legitimate *sigh*
            Even worse: 10 *failed* keys/hr
            Duplication counts towards Steam's _failure rate limit_,
            hence why we've worked so hard above to figure out what we already own
            """
            current_animation = animation[seconds % len(animation)]
            print(
                f"Waiting for rate limit to go away (takes an hour after first key insert) {current_animation}",
                end="\r",
            )
            time.sleep(1)
            seconds = seconds + 1
            if seconds >= RATE_LIMIT_MAX_WAIT:
                print(
                    f"\nSteam is still rate-limiting after {RATE_LIMIT_MAX_WAIT // 60} minutes; "
                    "stopping the run. This key was not recorded -- rerun later to continue."
                )
                log(f"redeem_steam_keys: 53 persisted beyond {RATE_LIMIT_MAX_WAIT}s; aborting run")
                sys.exit(1)
            if seconds % 600 == 0:
                # NOTE: Steam counts EVERY activation POST as a recent attempt,
                # so a once-a-minute probe inside the blocked window keeps
                # re-arming it (seen live 2026-11-10: probing every 60s never
                # let the failure window expire). Probe every 10 minutes so the
                # window can actually drain; progress then resumes within at
                # most 10 minutes of real clearance.
                code = _redeem_steam(session, key["redeemed_key_val"], quiet=True)

        write_key(code, key)
        if sibling_codes.get(title) is None:
            sibling_codes[title] = code
        if appid != None and sibling_codes.get(appid) is None:
            sibling_codes[appid] = code


VERIFY_REPORT = "steam_keys_status.csv"


def verify_steam_keys(humble_keys):
    """Report-only cross-check of Humble keys against Steam's live ownership.

    "Redeemed" in an output file *should* mean the game is owned on Steam; a
    crash, a dead session, or a mis-recorded run can break that promise
    without either side noticing. Every Steam key is compared to the current
    owned-app set -- exact app-id first (the ids include store-delisted apps
    the catalogue omits), title matching only where Humble supplies no id --
    and the result lands in steam_keys_status.csv with the interesting rows
    called out on screen. Nothing is redeemed here.
    """
    _api_key, _steamid = load_steam_api_config()
    steam_session = None if (_api_key and _steamid) else steam_login()
    if steam_session is None:
        print("Web API key + SteamID64 configured -- verifying without a Steam sign-in.")
    else:
        print("Successfully signed in on Steam.")
    owned_app_ids, owned_app_details = get_owned_apps(
        steam_session, build_humble_name_map(humble_keys)
    )

    catalog_index = (
        build_ownership_index(owned_app_details) if owned_app_details is not None else None
    )
    catalog_names = build_catalog_name_index()
    search_cache = {}

    # Same recorded-history maps the auto-redeem filter uses, per file, so the
    # report can show which keys earlier runs already handled (and label them).
    file_labels_by_keyval = {}
    file_labels_by_entry = {}
    for filter_file in ("errored.csv", "already_owned.csv", "redeemed.csv"):
        try:
            with open(filter_file, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.reader(f):
                    if not row or row[0].strip() == "gamekey":
                        continue
                    if len(row) > 2 and row[2].strip():
                        val = row[2].strip()
                        file_labels_by_keyval.setdefault(val, [])
                        if filter_file not in file_labels_by_keyval[val]:
                            file_labels_by_keyval[val].append(filter_file)
                    if len(row) > 3 and row[3].strip():
                        entry = (row[0].strip(), row[3].strip())
                        file_labels_by_entry.setdefault(entry, [])
                        if filter_file not in file_labels_by_entry[entry]:
                            file_labels_by_entry[entry].append(filter_file)
        except FileNotFoundError:
            pass

    headers = [
        "gamekey", "keyindex", "human_name", "redeemed_key_val",
        "steam_app_id", "revealed", "owned_on_steam", "match_source", "recorded_in",
    ]
    rows = []
    for key in humble_keys:
        title = key_title(key)
        appid = key.get("steam_app_id")
        revealed = "yes" if "redeemed_key_val" in key else "no"

        if owned_app_details is None:
            key_index = build_ownership_index(
                search_owned_candidates(steam_session, title, owned_app_ids, search_cache)
            )
        else:
            key_index = catalog_index

        if appid is not None:
            owned = "owned" if appid in owned_app_ids else "not-owned"
            source = "exact-appid"
        elif catalogue_owned_appid(catalog_names, title, owned_app_ids) is not None:
            # The store catalogue names this entry and the account already owns
            # that app -- Humble shipped the key without its app id.
            owned, source = "owned", "catalog-name"
        else:
            verdict, _score, _matched = classify_ownership(key_index, key)
            if verdict == OWNED:
                owned, source = "owned", "title"
            elif verdict == UNCERTAIN:
                owned, source = "uncertain", "title"
            else:
                owned, source = "not-owned", "title"

        labels = []
        value = key.get("redeemed_key_val")
        if value and value in file_labels_by_keyval:
            labels.extend(file_labels_by_keyval[value])
        keyindex = key.get("keyindex")
        if keyindex is not None:
            entry = (str(key.get("gamekey")), str(keyindex))
            if entry in file_labels_by_entry:
                labels.extend(file_labels_by_entry[entry])
        labels = list(dict.fromkeys(labels))  # key value and entry often hit the same file

        rows.append({
            "gamekey": key.get("gamekey", ""),
            "keyindex": key.get("keyindex", ""),
            "human_name": title,
            "redeemed_key_val": key.get("redeemed_key_val", ""),
            "steam_app_id": appid if appid is not None else "",
            "revealed": revealed,
            "owned_on_steam": owned,
            "match_source": source if appid is None or owned == "owned" else "",
            "recorded_in": ";".join(labels),
        })

    with open(VERIFY_REPORT, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    n_revealed = sum(1 for r in rows if r["revealed"] == "yes")
    verified = [r for r in rows if r["revealed"] == "yes" and r["owned_on_steam"] == "owned"]
    suspects = [r for r in rows if r["revealed"] == "yes" and r["owned_on_steam"] == "not-owned"]
    unowned_unrevealed = [r for r in rows if r["revealed"] == "no" and r["owned_on_steam"] == "not-owned"]
    owned_unrevealed = [r for r in rows if r["revealed"] == "no" and r["owned_on_steam"] == "owned"]
    retries = [r for r in rows if r["owned_on_steam"] == "not-owned"
               and any(f in (r["recorded_in"] or "") for f in ("errored.csv", "already_owned.csv"))]

    print(f"{len(rows)} Steam keys checked -> full detail in {VERIFY_REPORT}")
    print(f"  revealed and owned on Steam (redeemed): {len(verified)}")
    print(f"  revealed but NOT owned on Steam:        {len(suspects)}"
          "  <-- a past run recorded a redeem Steam never applied, or the key was redeemed elsewhere/gifted")
    print(f"  unrevealed but owned on Steam:          {len(owned_unrevealed)}"
          "  (gift links deliberately preserved; skipped as owned by design)")
    print(f"  unrevealed and not owned on Steam:      {len(unowned_unrevealed)}"
          "  (genuine candidates for the next auto-redeem run)")
    if retries:
        print(f"  keys recorded failed/owned in earlier runs but now unowned: {len(retries)}"
          "  <-- earlier-recorded results look wrong; candidates to retry")

    if suspects:
        print("Revealed-but-not-owned keys:")
        for row in suspects[:40]:
            print(f"    {row['human_name']}"
                  + (f"  [recorded in {row['recorded_in']}]" if row["recorded_in"] else ""))
        if len(suspects) > 40:
            print(f"    ... and {len(suspects) - 40} more (see {VERIFY_REPORT})")
    log(
        f"verify: {len(rows)} keys; redeemed+owned {len(verified)}; "
        f"revealed-not-owned {len(suspects)}; unrevealed {len(rows) - n_revealed}"
    )


def export_mode(humble_session,order_details):
    cls()

    export_key_headers = ['human_name','redeemed_key_val','is_gift','key_type_human_name','is_expired','steam_ownership']

    steam_session = None
    reveal_unrevealed = False
    confirm_reveal = False

    owned_app_ids = None
    owned_app_details = {}

    keys = []
    
    print("Please configure your export:")
    export_steam_only = prompt_yes_no("Export only Steam keys?")
    export_revealed = prompt_yes_no("Export revealed keys?")
    export_unrevealed = prompt_yes_no("Export unrevealed keys?")
    if(not export_revealed and not export_unrevealed):
        print("That leaves 0 keys...")
        sys.exit()
    if(export_unrevealed):
        reveal_unrevealed = prompt_yes_no("Reveal all unrevealed keys? (This will remove your ability to claim gift links on these)")
        if(reveal_unrevealed):
            extra = "Steam " if export_steam_only else ""
            confirm_reveal = prompt_yes_no(f"Please CONFIRM that you would like ALL {extra}keys on Humble to be revealed, this can't be undone.")
    steam_config = prompt_yes_no("Would you like to sign into Steam to detect ownership on the export data?")
    
    if(steam_config):
        steam_session = steam_login()
        if(verify_logins_session(steam_session)[1]):
            owned_app_ids, owned_app_details = get_owned_apps(
                steam_session,
                build_humble_name_map(
                    list(find_dict_keys(order_details, "steam_app_id", True))
                ),
            )
            if owned_app_details is None:
                # No Web API key, so there is no catalogue to match names against.
                # Ownership is still exact on the app IDs Humble supplies.
                owned_app_details = {}
    
    export_index = build_ownership_index(owned_app_details)
    catalog_names = build_catalog_name_index()

    desired_keys = "steam_app_id" if export_steam_only else "key_type_human_name"
    keylist = list(find_dict_keys(order_details,desired_keys,True))

    for idx,tpk in enumerate(keylist):
        revealed = "redeemed_key_val" in tpk
        export = (export_revealed and revealed) or (export_unrevealed and not revealed)

        if(export):
            if(export_unrevealed and confirm_reveal):
                # Redeem key if user requests all keys to be revealed
                tpk["redeemed_key_val"] = redeem_humble_key(humble_session,tpk)
            
            if(owned_app_ids != None and "steam_app_id" in tpk):
                # User requested Steam Ownership info
                owned = tpk["steam_app_id"] in owned_app_ids
                if(not owned and not tpk.get("steam_app_id")):
                    # Humble shipped no app id; consult the store catalogue.
                    gate_appid = catalogue_owned_appid(
                        catalog_names, key_title(tpk), owned_app_ids
                    )
                    owned = gate_appid is not None
                if(not owned):
                    # Do a search to see if user owns it
                    verdict, _score, _appid = classify_ownership(export_index, tpk)
                    owned = verdict == OWNED
                tpk["steam_ownership"] = owned
            
            keys.append(tpk)
    
    ts = time.strftime("%Y%m%d-%H%M%S")
    filename = f"humble_export_{ts}.csv"
    with open(filename, 'w', encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=export_key_headers, extrasaction="ignore")
        writer.writeheader()
        for key in keys:
            writer.writerow({col: key.get(col, "") for col in export_key_headers})

    print(f"Exported to {filename}")


REVEAL_CHOICE_REPORT = "revealed_choice.csv"


def list_choice_months(order_details):
    """Choice orders only, newest first (the same signal the chooser keys off)."""
    months = [o for o in order_details if "choice_url" in o.get("product", {})]
    months.sort(key=lambda m: str(m.get("created", "")), reverse=True)
    return months


def _month_needles(needle):
    """Match variants for a --reveal-choice filter.

    Humble's Choice pages are named like "november-2026"; "2026-11" should
    reach the same month, so numeric forms also expand to a spelled-month
    variant in both orders. Anything that is not a year-month number matches
    literally as typed.
    """
    needle = needle.strip().lower()
    match = (
        re.search(r"(\d{4})[-_](\d{1,2})\b", needle)
        or re.search(r"(\d{1,2})[-_](\d{4})\b", needle)
    )
    variants = [needle]
    if match:
        year_part, other = match.group(1), match.group(2)
        month_number = int(other) if len(year_part) == 4 else int(year_part)
        if 1 <= month_number <= 12:
            month_name = calendar.month_name[month_number].lower()
            if len(year_part) == 4:
                variants.append(f"{year_part}-{month_name}")
                variants.append(f"{month_name}-{year_part}")
            else:
                variants.append(f"{other}-{month_name}")
                variants.append(f"{month_name}-{other}")
    return variants


def reveal_choice_keys(humble_session, order_details, month_filter, assume_yes=False):
    """Reveal (allocate) the Steam keys inside Humble Choice orders.

    Choice keys are the most exposed key stock on Humble: Humble allocates a
    key to the account only at reveal, publishers add retroactive expirations,
    and pools go "temporarily exhausted" without notice. The auto-redeem flow
    deliberately skips keys of games Steam already owns (their gift links are
    preserved by design), so owned titles in a Choice month would otherwise
    stay unrevealed forever. This mode reveals and records those keys; the
    ability to claim gift links for the revealed titles is given up.
    """
    months = list_choice_months(order_details)
    if month_filter:
        needles = _month_needles(month_filter)

        def _filter_match(m):
            product = m["product"]
            hay = " ".join(
                str(product.get(k, "")).lower()
                for k in ("choice_url", "human_name", "machine_name")
            )
            return any(n in hay for n in needles)

        months = [m for m in months if _filter_match(m)]
    if not months:
        print(f"No Humble Choice months matched ({month_filter or 'all months'}).")
        log("reveal-choice: no matching Choice months")
        return

    handled_values, handled_entries, handled_errored_names = read_recorded_history()
    plan = []
    plan_month_of = {}
    unchosen = []
    for month in months:
        product = month.get("product", {})
        month_name = product.get("human_name") or product.get("choice_url", "?")
        if month.get("choices_remaining", 0):
            # Content nobody has chosen yet has no keys to reveal; the chooser
            # mode is the tool for that (and can auto-redeem right after).
            unchosen.append(month_name)
            continue
        for tpk in find_dict_keys(month, "steam_app_id", True):
            if tpk.get("is_gift"):
                continue
            if "redeemed_key_val" in tpk:
                continue
            if tpk.get("redeemed_key_val") in handled_values and tpk.get("redeemed_key_val"):
                continue
            keyindex = tpk.get("keyindex")
            if keyindex is not None and (str(tpk.get("gamekey")), str(keyindex)) in handled_entries:
                continue
            if key_title(tpk).strip().lower() in handled_errored_names:
                continue
            plan.append(tpk)
            plan_month_of[id(tpk)] = month_name

    if not plan:
        if unchosen:
            print(
                "No unrevealed Steam keys in the matched Choice orders, but these months "
                "have unchosen content (no keys exist until you pick the games; run mode [3] to choose):"
            )
            for month_name in unchosen:
                print(f"  - {month_name}")
        else:
            print("Every Steam key in the matched Choice orders is already revealed.")
        log("reveal-choice: nothing unrevealed to do")
        return

    per_month = {}
    for tpk in plan:
        per_month.setdefault(plan_month_of[id(tpk)], []).append(tpk)
    print(f"{len(plan)} unrevealed Steam key(s) in the matched Choice orders:")
    for month_name, keys in per_month.items():
        print(f"  {month_name}: {len(keys)}")
        for tpk in keys:
            print(f"    - {key_title(tpk)}")
    if unchosen:
        print("Months with unchosen content (no keys exist until the games are chosen; run mode [3] for those):")
        for month_name in unchosen:
            print(f"  - {month_name}")
    print("Revealing allocates the real keys to your account permanently; gift links for these titles cannot be created afterwards.")
    if not assume_yes and not prompt_yes_no(f"Reveal these {len(plan)} key(s) now?"):
        log("reveal-choice: declined at the plan gate")
        return

    new_report = (
        not os.path.exists(REVEAL_CHOICE_REPORT)
        or os.path.getsize(REVEAL_CHOICE_REPORT) == 0
    )
    handle = _open_output_file(REVEAL_CHOICE_REPORT, newline="")
    writer = csv.writer(handle)
    if new_report:
        writer.writerow(["gamekey", "human_name", "redeemed_key_val", "keyindex", "month"])

    revealed = 0
    failed = 0
    for tpk in plan:
        title = key_title(tpk)
        print(title)
        value = redeem_humble_key(humble_session, tpk)
        if not value:
            # redeem_humble_key already printed and logged the exact reason.
            failed += 1
            time.sleep(REDEEM_DELAY)
            continue
        writer.writerow([
            tpk.get("gamekey"), title, value,
            tpk.get("keyindex"), plan_month_of[id(tpk)],
        ])
        handle.flush()
        revealed += 1
        log(f"reveal-choice: revealed {title!r} ({plan_month_of[id(tpk)]})")
        time.sleep(REDEEM_DELAY)

    print(f"Done: {revealed} revealed, {failed} failed. Details: {REVEAL_CHOICE_REPORT} and error.log.")
    log(f"reveal-choice finished: revealed {revealed}, failed {failed} of {len(plan)}")


def choose_games(humble_session,choice_month_name,identifier,chosen):
    for choice in chosen:
        display_name = choice["display_item_machine_name"]
        if "tpkds" not in choice:
            webbrowser.open(f"{HUMBLE_SUB_PAGE}{choice_month_name}/{display_name}")
        else:
            payload = {
                "gamekey":choice["tpkds"][0]["gamekey"],
                "parent_identifier":identifier,
                "chosen_identifiers[]":display_name,
                "is_multikey_and_from_choice_modal":"false"
            }
            try:
                status, res = perform_post(humble_session, HUMBLE_CHOOSE_CONTENT, payload)
            except SeleniumPostError as e:
                print("Error choosing " + choice["title"])
                print(f"  {e}")
                log(f"choose_content {choice['title']}: {e}")
                continue
            # The old check was inverted: a genuine failure ("success": false)
            # hit the success arm and printed "Chose game", while a reply
            # without the key raised KeyError. Anything that is not an
            # explicit success in a dict is an error here.
            if isinstance(res, dict) and res.get("success"):
                print("Chose game " + choice["title"])
            else:
                print("Error choosing " + choice["title"])
                print("  " + repr(res)[:300] + ("" if res is not None else f" (HTTP {status}, non-JSON body)"))


def humble_chooser_mode(humble_session,order_details):
    try_redeem_keys = []
    months = get_choices(humble_session,order_details)
    first = True
    for month in months:
        redeem_all = None
        if(first):
            redeem_keys = prompt_yes_no("Would you like to auto-redeem these keys after? (Will require Steam login)")
            first = False
        
        ready = False
        while not ready:
            cls()
            if month["choice_data"].get("usesChoices",True):
                remaining = month["choices_remaining"]
                print()
                print(month["product"]["human_name"])
                print(f"Choices remaining: {remaining}")
            else:
                remaining = len(month["available_choices"])
            print("Available Games:\n")
            choices = month["available_choices"]
            for idx,choice in enumerate(choices):
                title = choice["title"]
                rating_text = ""
                rating_block = choice.get("user_rating")
                if(isinstance(rating_block, dict) and "review_text" in rating_block and "steam_percent|decimal" in rating_block):
                    rating = rating_block["review_text"].replace('_',' ')
                    percentage = str(int(rating_block["steam_percent|decimal"]*100)) + "%"
                    rating_text = f" - {rating}({percentage})"
                exception = ""
                if "tpkds" not in choice:
                    # These are weird cases that should be handled by Humble.
                    exception = " (Must be redeemed through Humble directly)"
                print(f"{idx+1}. {title}{rating_text}{exception}")
            if(redeem_all == None and remaining == len(choices)):
                redeem_all = prompt_yes_no("Would you like to redeem all?")
            else:
                redeem_all = False
            
            if(redeem_all):
                user_input = [str(i+1) for i in range(0,len(choices))]
            else:
                if(redeem_keys):
                    auto_redeem_note = "(We'll auto-redeem any keys activated via the webpage if you continue after!)"
                else:
                    auto_redeem_note = ""
                print("\nOPTIONS:")
                print("To choose games, list the indexes separated by commas (e.g. '1' or '1,2,3')")
                print(f"Or type just 'link' to go to the webpage for this month {auto_redeem_note}")
                print("Or just press Enter to move on.")

                user_input = [uinput.strip() for uinput in input().split(',') if uinput.strip() != ""]

            if(len(user_input) == 0):
                ready = True
            elif(user_input[0].lower() == 'link'):
                webbrowser.open(HUMBLE_SUB_PAGE + month["product"]["choice_url"])
                if redeem_keys:
                    # May have redeemed keys on the webpage.
                    try_redeem_keys.append(month["gamekey"])
            else:
                invalid_option = lambda option: (
                    not option.isnumeric()
                    or option == "0" 
                    or int(option) > len(choices)
                )
                invalid = [option for option in user_input if invalid_option(option)]

                if(len(invalid) > 0):
                    print("Error interpreting options: " + ','.join(invalid))
                    time.sleep(2)
                else:
                    user_input = set(int(opt) for opt in user_input) # Uniques
                    chosen = [choice for idx,choice in enumerate(choices) if idx+1 in user_input]
                    # This weird enumeration is to keep it in original display order

                    if len(chosen) > remaining:
                        print(f"Too many games chosen, you have only {remaining} choices left")
                        time.sleep(2)
                    else:
                        print("\nGames selected:")
                        for choice in chosen:
                            print(choice["title"])
                        confirmed = prompt_yes_no("Please type 'y' to confirm your selection")
                        if confirmed:
                            choice_month_name = month["product"]["choice_url"]
                            identifier = month["parent_identifier"]
                            choose_games(humble_session,choice_month_name,identifier,chosen)
                            if redeem_keys:
                                try_redeem_keys.append(month["gamekey"])
                            ready = True
    if(first):
        print("No Humble Choices need choosing! Look at you all up-to-date!")
    else:
        print("No more unchosen Humble Choices")
        if(redeem_keys and len(try_redeem_keys) > 0):
            print("Redeeming keys now!")
            updated_monthlies = humble_session.execute_async_script(getHumbleOrders.replace('%optional%',json.dumps(try_redeem_keys)))
            if not isinstance(updated_monthlies, list):
                # The subset refetch failed; the just-chosen keys simply do
                # not auto-redeem this run instead of crashing.
                print("Could not refetch the chosen orders; skipping auto-redeem of the just-chosen keys.")
                log(f"chooser: subset refetch failed ({str(updated_monthlies)[:200]})")
            else:
                chosen_keys = list(find_dict_keys(updated_monthlies,"steam_app_id",True))
                redeem_steam_keys(humble_session,chosen_keys)

def cls():
    os.system('cls' if os.name=='nt' else 'clear')
    print_main_header()

def print_main_header():
    print("-=FailSpy's Humble Bundle Helper!=-")
    print("--------------------------------------")

def require_humble_orders(order_details, context):
    """A list of Humble orders, or a refuse-point marker dict on total failure.

    getHumbleOrders used to return [] whenever a detail fetch failed, and a
    run then behaved as a silent no-op: 0 keys, an empty export, "no
    choices". Partial failures keep the successful orders; a total failure
    lands here and stops the run with the reason.
    """
    if isinstance(order_details, list):
        return order_details
    reason = str(order_details.get("reason", "")) if isinstance(order_details, dict) else ""
    print(f"Humble order details could not be fetched ({context}).")
    if reason:
        print(f"  {reason}")
    print("Check the Humble site in a real browser (sign-in state / Cloudflare challenge), then rerun.")
    log(f"humble orders fetch failed ({context}): {reason or 'total failure marker'}")
    sys.exit(1)


def main():
    global INTERACTIVE_MATCHING
    INTERACTIVE_MATCHING = "--interactive" in sys.argv
    if INTERACTIVE_MATCHING:
        print("Interactive matching on: you'll be asked about ambiguous titles.")

    # Create a consistent session for Humble API use
    driver = get_headless_driver()
    humble_login(driver)
    print("Successfully signed in on Humble.")

    print("Getting order details, please wait")

    order_details = driver.execute_async_script(getHumbleOrders.replace('%optional%',''))
    order_details = require_humble_orders(order_details, "the whole run")

    if "--reveal-choice" in sys.argv:
        # Targeted key-stock protection: reveal (allocate) the unrevealed
        # Steam keys inside Humble Choice orders -- normally the ones the
        # auto-redeem flow skips forever because the game is already owned.
        # An optional value narrows to one month: --reveal-choice 2026-11 or
        # --reveal-choice november. --yes skips the confirm prompt.
        idx = sys.argv.index("--reveal-choice")
        month_filter = None
        if len(sys.argv) > idx + 1 and not sys.argv[idx + 1].startswith("--"):
            month_filter = sys.argv[idx + 1]
        cls()
        reveal_choice_keys(
            driver, order_details, month_filter,
            assume_yes="--yes" in sys.argv,
        )
        close_output_files()
        return

    if "--verify" in sys.argv:
        desired_mode = "4"
    else:
        desired_mode = prompt_mode(order_details,driver)
    if(desired_mode == "2"):
        export_mode(driver,order_details)
        return
    if(desired_mode == "3"):
        humble_chooser_mode(driver,order_details)
        return
    if(desired_mode == "4"):
        cls()
        verify_steam_keys(list(find_dict_keys(order_details, "steam_app_id", True)))
        return

    # Auto-Redeem mode
    cls()
    unrevealed_keys = []
    revealed_keys = []
    steam_keys = list(find_dict_keys(order_details,"steam_app_id",True))

    # A gamekey is a whole Humble order and keyindex picks one game out of it, so
    # these files are matched per entry. Filtering on gamekey alone discarded every
    # other game in any order that had a single result recorded -- with bundle
    # orders holding dozens of games, that quietly hid hundreds of keys.
    original_length = len(steam_keys)
    seen_key_values, seen_entries, seen_errored_names = read_recorded_history()

    def already_handled(key):
        value = key.get("redeemed_key_val")
        if value and value in seen_key_values:
            return True
        keyindex = key.get("keyindex")
        if keyindex is not None and (str(key.get("gamekey")), str(keyindex)) in seen_entries:
            return True
        # Legacy errored.csv rows (written before the keyindex column) carry no
        # key value and no keyindex, so entry matching never saw them and dead
        # products burned redeem attempts on every run. Match those by recorded
        # title; same-product keys in other bundles share the product's fate,
        # and a title collision can only skip a key that would have errored the
        # same way. (errored.csv only: already_owned answers must stay per-key,
        # because one bundle's key can redeem content another bundle's could
        # not.)
        if key_title(key).strip().lower() in seen_errored_names:
            return True
        return False

    steam_keys = [key for key in steam_keys if not already_handled(key)]
    if len(steam_keys) != original_length:
        print("Filtered {} keys from previous runs".format(original_length - len(steam_keys)))

    for key in steam_keys:
        if "redeemed_key_val" in key:
            revealed_keys.append(key)
        else:
            # Has not been revealed via Humble yet
            unrevealed_keys.append(key)

    print(
        f"{len(steam_keys)} Steam keys total -- {len(revealed_keys)} revealed, {len(unrevealed_keys)} unrevealed"
    )

    will_reveal_keys = prompt_yes_no("Would you like to redeem on Humble as-yet un-revealed Steam keys?"
                                " (Revealing keys removes your ability to generate gift links for them)")
    if will_reveal_keys:
        try_already_revealed = prompt_yes_no("Would you like to attempt redeeming already-revealed keys as well?")
        # User has chosen to either redeem all keys or just the 'unrevealed' ones.
        redeem_steam_keys(driver, steam_keys if try_already_revealed else unrevealed_keys)
    else:
        # User has excluded unrevealed keys.
        redeem_steam_keys(driver, revealed_keys)

    # Cleanup
    close_output_files()


if __name__=="__main__":
    console_stderr = sys.stderr
    # Line-buffered: a hard crash still leaves every line already written on disk.
    LOG_STREAM = open(ERROR_LOG_FILE, "a", buffering=1, encoding="utf-8")
    sys.stderr = LOG_STREAM

    log("=" * 70)
    log(f"run started -- python {sys.version.split()[0]}, args {sys.argv[1:] or 'none'}")

    exit_code = 0
    try:
        main()
        log("run finished normally")
    except SystemExit as e:
        exit_code = e.code if isinstance(e.code, int) else 0
        log(f"run exited early (code {exit_code})")
    except BaseException:
        # Report while the log is still open, and to the terminal as well. The
        # previous arrangement closed sys.stderr in `finally`, so by the time the
        # interpreter tried to print the traceback it had nowhere to put it and
        # emitted "lost sys.stderr" plus a raw object dump instead.
        trace = traceback.format_exc()
        log("run FAILED:\n" + trace)
        exit_code = 1
        try:
            console_stderr.write("\n" + trace)
            console_stderr.write(f"\nThis traceback was also written to {ERROR_LOG_FILE}.\n")
            console_stderr.flush()
        except Exception:
            pass
    finally:
        close_output_files()
        sys.stderr = console_stderr
        try:
            LOG_STREAM.close()
        except Exception:
            pass

    sys.exit(exit_code)
