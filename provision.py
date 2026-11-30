#!/usr/bin/env python3
"""Entra ID provisioning tool — automates new-hire setup and offboarding.

Commands:
  list-users            all users in the tenant (auth smoke test)
  discover 619          role accounts for a property number
  discover manager619   accounts matching a UPN prefix
  new                   create a fresh account for the hire in hire.yaml
  reuse                 hand an existing role account to the hire in hire.yaml
  terminate <upn>       offboard: disable, revoke sessions, strip groups/licenses
  skus                  list license SKU IDs for config.yaml
  capture-signature     save your Outlook signature for --open-draft to append
  sign-out              forget the cached delegated sign-in (refresh token)

new, reuse, and terminate accept --dry-run: reads still hit the API so the
output is realistic, but every write is replaced with a "[dry-run] would ..."
line. Every action is appended to logs/provision-<date>.log — actions only,
never passwords or personal contact details.
"""

import argparse
import base64
import getpass
import html
import io
import json
import os
import platform
import re
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from graph_api import (
    ATTACHMENT_UPLOAD_LIMIT,
    AUTH_METHOD_PATHS,
    PASSWORD_METHOD_TYPE,
    ConfigError,
    DelegatedGraphClient,
    GraphClient,
    GraphError,
    forget_sign_in,
)

BASE_DIR = Path(__file__).parent
LOG_DIR = BASE_DIR / "logs"
SIGNATURE_DIR = BASE_DIR / "signature"
USER_FIELDS = (
    "id,displayName,userPrincipalName,accountEnabled,jobTitle,"
    "givenName,surname,officeLocation"
)


# Group IDs in config.yaml are Entra object IDs. Anything else (a name, a
# truncated paste) would come back from Graph as a 400 rather than a 404.
GUID_RE = re.compile(r"[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")


class ProvisionError(Exception):
    """A provisioning step can't proceed; the message says why."""


def operator_tag():
    """Who is running the tool, as OS user @ machine, for the audit log."""
    try:
        user = getpass.getuser()
    except Exception:   # no login name available (odd service contexts)
        user = "?"
    return f"{user}@{platform.node() or '?'}"


OPERATOR = operator_tag()


def audit(message):
    """Append a timestamped line to today's audit log.

    Actions only — passwords and personal contact details never go in.
    Each line is tagged with the operator (OS user and machine), so the
    log says who ran what; it is still a local text file, so Entra's own
    audit log remains the authoritative record of what the app changed.
    """
    LOG_DIR.mkdir(exist_ok=True)
    now = datetime.now()
    path = LOG_DIR / f"provision-{now:%Y-%m-%d}.log"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{now:%Y-%m-%d %H:%M:%S}  [{OPERATOR}]  {message}\n")


def act(message):
    """Print an action line and record it in the audit log."""
    print(f"  {message}")
    audit(message)


class HireLoader(yaml.SafeLoader):
    """SafeLoader minus the number types.

    YAML 1.1, which PyYAML implements, turns an unquoted 050 into the
    octal integer 40 and 1e3 into a float. Nothing in hire.yaml is a
    number — a property number is a label — so numbers stay text here.
    Booleans still resolve, because copy_rpm and the platforms map use
    them; a name that YAML reads as a boolean ("No") is caught in
    load_hire instead.
    """


HireLoader.yaml_implicit_resolvers = {
    first: [
        (tag, regexp) for tag, regexp in resolvers
        if tag not in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:float")
    ]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}

# hire.yaml fields that are always text, whatever YAML made of them.
HIRE_TEXT_FIELDS = (
    "first_name", "last_name", "title", "property_number", "property_name",
    "reuse_upn", "login_info_email", "rpm_email",
)


def load_yaml(name, hint, loader=yaml.SafeLoader):
    path = BASE_DIR / name
    if not path.exists():
        raise ProvisionError(f"{name} not found — {hint}")
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)
    except yaml.YAMLError as exc:
        raise ProvisionError(f"{name} is not valid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ProvisionError(f"{name} must be a mapping of field: value lines")
    return data


def load_config():
    return load_yaml(
        "config.yaml", "copy config.example.yaml and fill in your tenant's values"
    )


def load_hire():
    hire = load_yaml(
        "hire.yaml", "create it with the fields from the hire form (see README)",
        loader=HireLoader,
    )
    cleaned = {}
    for key, value in hire.items():
        if key in HIRE_TEXT_FIELDS:
            if isinstance(value, bool):
                # YAML 1.1 reads an unquoted No, Yes, On or Off as a boolean —
                # and "No" is a real surname.
                raise ProvisionError(
                    f"hire.yaml: {key} reads as a yes/no value — put it in quotes, "
                    f'for example {key}: "{"Yes" if value else "No"}"'
                )
            if value is not None:
                value = str(value)
        # Stray whitespace from copy-paste would otherwise reach the account's
        # attributes and defeat title matching.
        cleaned[key] = value.strip() if isinstance(value, str) else value
    # Checked after stripping, so a whitespace-only name can't slip through
    # as "present" and become an empty givenName.
    missing = [field for field in ("first_name", "last_name") if not cleaned.get(field)]
    if missing:
        raise ProvisionError(f"hire.yaml is missing {', '.join(missing)}")
    return cleaned


def temp_password():
    """Random temporary password meeting Entra's default complexity rules."""
    rng = secrets.SystemRandom()
    chars = (
        [rng.choice(string.ascii_uppercase) for _ in range(4)]
        + [rng.choice(string.ascii_lowercase) for _ in range(6)]
        + [rng.choice(string.digits) for _ in range(3)]
        + [rng.choice("!@#$%")]
    )
    rng.shuffle(chars)
    return "".join(chars)


def print_user(user, last_sign_in=None):
    """One account per line, plus who holds it: a role account displays as
    "{title} at {property}", so the person's name lives in givenName and
    surname and is what the reuse-or-new decision turns on."""
    name = user.get("displayName") or "(no name)"
    upn = user.get("userPrincipalName") or "?"
    status = "enabled" if user.get("accountEnabled") else "DISABLED"
    line = f"  {name:<24}  {upn:<48}  [{status}]"
    if user.get("jobTitle"):
        line += f"  {user['jobTitle']}"
    print(line)
    holder = " ".join(
        part for part in (user.get("givenName"), user.get("surname")) if part
    )
    details = []
    if holder:
        details.append(f"held by: {holder}")
    if user.get("officeLocation"):
        details.append(f"office: {user['officeLocation']}")
    if details:
        print(f"{'':28}" + "  ·  ".join(details))
    if last_sign_in:
        print(f"{'':28}last sign-in: {last_sign_in}")


def get_user_with_sign_in(client, upn, fields=USER_FIELDS):
    """One user plus signInActivity when the tenant allows reading it
    (AuditLog.Read.All and an Entra ID P1 license); the plain fields
    otherwise. None when no such account exists.

    Two requests on purpose. Graph answers a signInActivity select only
    when the user is addressed by object ID — keyed by UPN it is refused
    (a 400, or a 404 that would read as "no such account"). So the account
    is found by UPN first, and its sign-in activity is then read by the ID
    that lookup returned. Without the activity the account still comes
    back; only the last-sign-in line is missing.
    """
    user = client.get_user(upn, fields)
    if not user:
        return None
    try:
        activity = client.get_user(user["id"], "id,signInActivity")
    except GraphError as exc:
        if exc.status not in (400, 403):
            raise
        activity = None
    if activity and activity.get("signInActivity"):
        user = dict(user, signInActivity=activity["signInActivity"])
    return user


SIGN_IN_KINDS = (
    ("lastSuccessfulSignInDateTime", "successful"),
    ("lastSignInDateTime", "interactive"),
    ("lastNonInteractiveSignInDateTime", "non-interactive"),
)


def last_sign_in(user):
    """The account's most recent sign-in from signInActivity, as text, or None.

    lastSignInDateTime counts interactive sign-ins only. A role account
    used every day through the Outlook mobile app refreshes its tokens
    without one and would look abandoned — and the reuse-or-new decision
    turns on this column — so the latest of the interactive,
    non-interactive and last-successful stamps is shown, with its kind.
    """
    activity = user.get("signInActivity") or {}
    stamps = [(activity[key], kind) for key, kind in SIGN_IN_KINDS if activity.get(key)]
    if not stamps:
        return None
    when, kind = max(stamps)   # ISO-8601 UTC stamps order chronologically as text
    return f"{when} ({kind})"


def role_number(local, config):
    """The property number of a role-format local part ("manager619" ->
    "619"), or None when it doesn't start with a configured role prefix."""
    roles = (config.get("naming") or {}).get("roles") or []
    for role in roles:
        rest = local[len(str(role)):]
        if local.startswith(str(role)) and rest.isdigit():
            return rest
    return None


def reuse_concerns(upn, user, hire, config):
    """Reasons the reuse target looks like the wrong account.

    reuse resets the password, revokes sessions, renames the account and
    wipes its MFA methods — on an active employee's account that is a
    lockout, so anything that doesn't look like a departed holder's role
    account is called out: a UPN that isn't a configured role prefix, a
    role account at a different property than hire.yaml names, or an
    account that is still enabled.
    """
    concerns = []
    local = upn.split("@", 1)[0]
    roles = (config.get("naming") or {}).get("roles") or []
    if roles:
        number = role_number(local, config)
        numbers = property_numbers(hire.get("property_number"))
        if number is None:
            concerns.append(
                f"{local} is not a role account (naming.roles: {', '.join(map(str, roles))})"
            )
        elif numbers and number not in numbers:
            concerns.append(
                f"{local} belongs to property {number}, but hire.yaml says "
                f"{property_label(hire.get('property_number'))}"
            )
    if user.get("accountEnabled"):
        when = last_sign_in(user)
        concerns.append(
            "the account is enabled — someone may still be using it"
            + (f" (last sign-in {when})" if when else "")
        )
    return concerns


def tenant_domain(config, required=True):
    domain = (config.get("tenant") or {}).get("domain")
    if not domain and required:
        raise ProvisionError("no tenant.domain in config.yaml")
    return domain


def announce_tenant(client, config):
    """Say which tenant a write command is about to touch — the app's
    tenant from .env and the domain from config.yaml — before anything
    happens, so a swapped .env or a stale shell variable can't go unseen."""
    tenant_id = getattr(client, "tenant_id", None) or "?"
    domain = tenant_domain(config, required=False)
    act(f"tenant: {tenant_id}" + (f" ({domain})" if domain else ""))


# Letters that NFKD decomposition can't reduce to an ASCII base letter — they
# have no decomposition, so without this table they would simply vanish
# ("Øyvind Strauß" -> ystrau@, wrong initial and a cut-off surname).
TRANSLITERATIONS = str.maketrans({
    "ß": "ss", "ẞ": "SS",
    "ø": "o", "Ø": "O",
    "æ": "ae", "Æ": "AE",
    "œ": "oe", "Œ": "OE",
    "ł": "l", "Ł": "L",
    "đ": "d", "Đ": "D",
    "ð": "d", "Ð": "D",
    "þ": "th", "Þ": "Th",
    "ı": "i",
    "ħ": "h", "Ħ": "H",
    "ŧ": "t", "Ŧ": "T",
})


def sanitize_local(text):
    """Reduce a name fragment to the ASCII letters/digits a UPN allows.

    Accented letters lose their accents (NFKD, then drop the combining
    marks); letters with no accent form to fall back to are transliterated
    first. Anything else that isn't an ASCII letter or digit is dropped.
    """
    text = str(text).translate(TRANSLITERATIONS)
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return "".join(ch for ch in ascii_text if ch.isalnum()).lower()


def property_numbers(value):
    """The property numbers named by a property_number value, in order.

    Some properties are run as one and written on the form as a pair —
    "720/721" — so a value may name several numbers; any non-digit run
    separates them. Returns a list of strings (empty when absent).
    """
    return re.findall(r"\d+", str(value or ""))


def property_label(value):
    """The property number as stamped on the account: "720", or "720/721"
    for a joined pair, normalized regardless of how the form spaced it."""
    return "/".join(property_numbers(value))


def is_corporate_title(hire, config):
    """True when the hire's title is one naming.corporate_titles lists —
    a role that belongs to the corporate office whatever property the form
    names (a Regional Property Manager oversees several)."""
    title = (hire.get("title") or "").strip().lower()
    titles = (config.get("naming") or {}).get("corporate_titles") or []
    return bool(title) and any(str(t).strip().lower() == title for t in titles)


def is_corporate(hire, config):
    """True when the hire belongs to the corporate office: at the corporate
    property, or in a title naming.corporate_titles marks as corporate."""
    corporate = str(config.get("corporate_property") or "50")
    if property_numbers(hire.get("property_number")) == [corporate]:
        return True
    return is_corporate_title(hire, config)


def apply_corporate_title(hire, config):
    """Default a corporate-title hire to the corporate property.

    A form for a corporate role often leaves the property blank or names
    whichever property the person happens to sit at. With no property
    number, the hire is placed at corporate_property so the department,
    groups and license all follow the corporate rules; a property the form
    did give is kept (it still stamps Department), but is_corporate() and
    the display name treat the hire as corporate regardless.
    """
    if is_corporate_title(hire, config) and not property_numbers(hire.get("property_number")):
        hire = dict(hire)
        hire["property_number"] = str(config.get("corporate_property") or "50")
    return hire


def property_entries(hire, config):
    """The config entries for each of the hire's property numbers."""
    properties = {str(k): v for k, v in (config.get("properties") or {}).items()}
    numbers = property_numbers(hire.get("property_number"))
    return [
        entry for entry in (properties.get(n) for n in numbers)
        if isinstance(entry, dict)
    ]


def enrich_from_property(hire, config):
    """Fill in hire fields the config property list can supply when absent.

    property_name comes from the property entry's name and rpm_email from
    its rpm, so hire.yaml only needs the property number once config.yaml
    knows the property. A joined pair like "720/721" takes its display
    name from joined_properties (falling back to the two names joined
    with "&") and CCs every distinct RPM. Explicit values still win.
    """
    entries = property_entries(hire, config)
    if not entries:
        return hire
    hire = dict(hire)
    label = property_label(hire.get("property_number"))
    if not hire.get("property_name"):
        joined = {str(k): v for k, v in (config.get("joined_properties") or {}).items()}
        override = joined.get(label) or joined.get("/".join(reversed(label.split("/"))))
        if isinstance(override, dict) and override.get("name"):
            hire["property_name"] = override["name"]
        else:
            names = [e["name"] for e in entries if e.get("name")]
            if names:
                hire["property_name"] = " & ".join(names)
    if not hire.get("rpm_email"):
        rpms = list(dict.fromkeys(e["rpm"] for e in entries if e.get("rpm")))
        if rpms:
            hire["rpm_email"] = "; ".join(rpms)
    return hire


def display_title(hire, config):
    """The hire's title as it should read on the account.

    Forms don't always word a title the way it should read in a display
    name, so naming.title_display maps the form's wording to the display
    one (e.g. "Concierge/Leasing" -> "Leasing Concierge"). It affects the
    display name alone: the Job title attribute records the form's exact
    wording, as do group and licensing matching. Unmapped titles pass
    through.
    """
    title = (hire.get("title") or "").strip()
    mapping = (config.get("naming") or {}).get("title_display") or {}
    for form_wording, shown in mapping.items():
        if str(form_wording).strip().lower() == title.lower():
            return str(shown)
    return title


def display_name_for(hire, config):
    """Role-style display name at properties, personal name at corporate.

    Accounts at a property display as "{title} at {property name}"; the
    corporate property (corporate_property in config.yaml, default "50")
    keeps "First Last". Falls back to the personal name when title or
    property name is missing.
    """
    at_property = bool(property_numbers(hire.get("property_number"))) and not is_corporate(hire, config)
    if at_property and hire.get("title") and hire.get("property_name"):
        return f"{display_title(hire, config)} at {hire['property_name']}"
    return f"{hire['first_name']} {hire['last_name']}"


RECENT_CREATE_WINDOW = timedelta(days=7)


def recent_account_for(client, hire):
    """An account created in the last week with the hire's exact name, or
    None.

    If a `new` run stopped after create_user succeeded, re-running it
    would find the first UPN taken, step to the next rung of the ladder
    and create a *second* account (and a second license seat) for the same
    person. The way to finish a half-done hire is `reuse --upn` on the
    account that already exists, so this check stops `new` and points
    there.
    """
    try:
        matches = client.find_users_by_name(
            hire["first_name"], hire["last_name"],
            "id,userPrincipalName,displayName,createdDateTime,accountEnabled",
        )
    except GraphError:
        return None   # the name check is a safety net, not a gate
    cutoff = datetime.now(timezone.utc) - RECENT_CREATE_WINDOW
    for user in matches:
        created = user.get("createdDateTime")
        if not created:
            continue
        try:
            when = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when >= cutoff:
            return user
    return None


def pick_upn(client, hire, config):
    """Find the first available UPN for the hire's name (see pick_address)."""
    return pick_address(client, hire, config)[0]


def pick_address(client, hire, config, own=None):
    """Find the first available UPN for the hire's name.

    Returns (address, already_own). `own` is the UPN of the account being
    provisioned, for the alias suggestion: an address that account itself
    already holds as an alias is the answer, not a collision, and comes
    back with already_own set.

    Tries first initial + last name, then two letters of the first name,
    three, and so on through the full first name; falls back to numbered
    variants if every letter-based one is taken.

    "Taken" means an existing UPN, or an address some user or group
    already receives mail at — a primary address, an alias in
    proxyAddresses (the tool itself suggests personal aliases for role
    accounts) or a mail nickname — since a UPN that collides with one of
    those would be an account whose mail lands somewhere else.
    """
    domain = tenant_domain(config)
    first = sanitize_local(hire["first_name"])
    last = sanitize_local(hire["last_name"])
    if not first and not last:
        raise ProvisionError("could not build a UPN from the hire's name — pass --upn")
    if first and last:
        stems = [f"{first[:i]}{last}" for i in range(1, len(first) + 1)]
    else:
        stems = [first or last]
    stems = list(dict.fromkeys(stems))
    candidates = stems + [f"{stems[-1]}{n}" for n in range(2, 10)]

    alias_check = True
    for local in candidates:
        upn = f"{local}@{domain}"
        existing = client.get_user(upn, "id,displayName")
        if existing is not None:
            holder = existing.get("displayName") or "existing account"
            print(f"  {upn} taken ({holder}) — trying next")
            continue
        if alias_check:
            try:
                holder = client.address_holder(local, domain)
            except GraphError as exc:
                # Still a usable answer: the UPN itself is free. But say so
                # loudly, since an alias collision would now go unnoticed.
                print(
                    f"  warning: could not check whether {upn} is already an email "
                    f"alias ({exc}) — verify in the admin center before relying on it"
                )
                alias_check = False
                holder = None
            # address_holder labels a user as "displayName, userPrincipalName".
            if holder and own and holder.lower().endswith(f", {own.lower()}"):
                return upn, True
            if holder:
                print(f"  {upn} taken as an email address ({holder}) — trying next")
                continue
        return upn, False
    raise ProvisionError("no available UPN found after trying every variant — pass --upn")


def groups_for(hire, config):
    """Every group the hire should join, from three sources:

    - the property's own groups (properties.<number>.groups — every
      property of a joined pair like "720/721")
    - corporate or site membership (groups.corporate / groups.site,
      chosen by comparing property_number to corporate_property)
    - the job title (groups.titles, case-insensitive exact match)

    Duplicates are collapsed, order preserved.
    """
    selected = []
    group_cfg = config.get("groups") or {}

    if property_numbers(hire.get("property_number")):
        # A joined pair contributes both properties' groups.
        for entry in property_entries(hire, config):
            selected += entry.get("groups") or []
        selected += group_cfg.get("corporate" if is_corporate(hire, config) else "site") or []

    title = (hire.get("title") or "").strip().lower()
    if title:
        for name, ids in (group_cfg.get("titles") or {}).items():
            if str(name).strip().lower() == title:
                selected += ids or []

    return list(dict.fromkeys(selected))


def choose_license(client, config, hire, held=()):
    """Pick the license SKU for this hire from config.yaml's licensing rules.

    The `licensing` section holds ordered fallback chains — corporate
    (property_number == corporate_property), maintenance (title contains a
    maintenance keyword), and default — whose entries are skuPartNumber
    values or skuId GUIDs. The first SKU in the hire's chain with free seats
    wins; a chain with one entry means "this SKU or nothing". Without a
    `licensing` section, the flat `license_sku` keeps its old behavior.

    `held` is the skuIds the account already carries (a reused role account
    that was only disabled keeps its license). One of them in the hire's
    chain means nothing to assign; one that another chain names is reported
    rather than doubled, since a second SKU is a second paid seat; one that
    no chain names (a free add-on, say) doesn't block the pick but is noted.

    Returns (sku_id, label, notes, problem): sku_id is None when nothing
    should be assigned, notes are act()-ready lines explaining the choice,
    and problem is set when the outcome should count as an issue.
    """
    held_ids = {str(sku).lower() for sku in held if sku}
    licensing = config.get("licensing")
    if not isinstance(licensing, dict):
        sku = config.get("license_sku")
        if not sku:
            return None, None, ["license skipped — no licensing rules in config.yaml"], None
        if str(sku).lower() in held_ids:
            return None, None, [f"license kept — the account already holds {sku}"], None
        return sku, str(sku), [], None

    title = (hire.get("title") or "").lower()
    keywords = [str(k).lower() for k in licensing.get("maintenance_keywords") or ["maintenance"]]

    if is_corporate(hire, config):
        chain, which = licensing.get("corporate"), "corporate"
    elif any(keyword in title for keyword in keywords):
        chain, which = licensing.get("maintenance"), "maintenance"
    else:
        chain, which = licensing.get("default"), "default"
    if not chain:
        return None, None, [f"license skipped — no licensing.{which} chain in config.yaml"], None

    try:
        skus = client.list_skus()
    except GraphError as exc:
        if exc.status == 403:
            problem = (
                "license not assigned — checking seat availability needs the "
                "LicenseAssignment.Read.All application permission (admin-consented)"
            )
        else:
            problem = f"license not assigned — could not read the tenant's license SKUs: {exc}"
        return None, None, [], problem
    by_key = {}
    for sku in skus:
        by_key[str(sku.get("skuId", "")).lower()] = sku
        by_key[str(sku.get("skuPartNumber", "")).lower()] = sku

    def part_of(sku_id):
        sku = by_key.get(str(sku_id).lower()) or {}
        return sku.get("skuPartNumber") or str(sku_id)

    notes = []
    if held_ids:
        def ids_of(entries):
            return {
                str(by_key[str(entry).lower()].get("skuId", "")).lower()
                for entry in entries or [] if str(entry).lower() in by_key
            }

        chain_ids = ids_of(chain)
        every_chain = ids_of(
            entry for key in ("corporate", "maintenance", "default")
            for entry in licensing.get(key) or []
        )
        kept = sorted(part_of(sku_id) for sku_id in held_ids & chain_ids)
        if kept:
            notes.append(
                f"license kept — the account already holds {', '.join(kept)} "
                f"(in the licensing.{which} chain)"
            )
            return None, None, notes, None
        # Only a SKU that some licensing chain names is a rival for the seat.
        # A free add-on the account happens to carry (Power Automate Free,
        # say) is no reason to leave the hire without a mailbox license.
        rivals = held_ids & every_chain
        if rivals:
            holding = ", ".join(sorted(part_of(sku_id) for sku_id in rivals))
            problem = (
                f"license not assigned — the account already holds {holding}, which "
                f"isn't in the licensing.{which} chain "
                f"({', '.join(str(entry) for entry in chain)}); swap it in the admin "
                "center (or remove it and re-run) rather than paying for two seats"
            )
            return None, None, notes, problem
        # Nothing here blocks the assignment, but it is named: if one of
        # these is a paid SKU the config never mentions, the operator sees
        # it rather than finding a second seat on the invoice.
        notes.append(
            "note — the account also holds "
            + ", ".join(sorted(part_of(sku_id) for sku_id in held_ids - every_chain))
            + ", which no licensing chain names; left in place — remove it in "
            "the admin center if it is a paid seat"
        )

    for entry in chain:
        sku = by_key.get(str(entry).lower())
        if sku is None:
            notes.append(f"license option {entry} not in this tenant — skipping it")
            continue
        part = sku.get("skuPartNumber") or sku.get("skuId")
        free = (sku.get("prepaidUnits") or {}).get("enabled", 0) - sku.get("consumedUnits", 0)
        if free <= 0:
            notes.append(f"no {part} seats free — trying next option")
            continue
        return sku["skuId"], f"{part} ({which} rule, {free} seat(s) free)", notes, None

    problem = (
        f"license not assigned — no seats free on any licensing.{which} option "
        f"({', '.join(str(entry) for entry in chain)})"
    )
    return None, None, notes, problem


def provision_extras(client, config, hire, user_id, dry, upn=None, join_dls=False,
                     held_licenses=()):
    """License and group membership, shared by new and reuse.

    Distribution lists print as manual steps unless join_dls asks for the
    Exchange Online PowerShell path. held_licenses is what the account
    already carries, so reuse doesn't stack a second SKU on a role account
    that kept its old one. Returns a list of issues rather than raising,
    so one failure doesn't abandon the remaining steps.
    """
    issues = []

    sku_id, label, notes, problem = choose_license(client, config, hire, held=held_licenses)
    for note in notes:
        act(note)
    if problem:
        act(problem)
        issues.append(problem)
    elif sku_id is None:
        pass  # the notes already said why nothing gets assigned
    elif dry:
        act(f"[dry-run] would assign license {label}")
    else:
        try:
            client.assign_license(user_id, sku_id)
            act(f"license assigned: {label}")
        except GraphError as exc:
            # Graph reports an exhausted SKU under the generic
            # Request_BadRequest code, so the message text is the only signal.
            if "available licenses" in str(exc):
                msg = "license not assigned — the last free seat was taken mid-run"
            else:
                msg = f"license not assigned — {exc}"
            act(msg)
            issues.append(msg)

    group_ids = groups_for(hire, config)
    if not group_ids:
        act("groups skipped — nothing mapped for this property or title in config.yaml")
        return issues

    pending_dls = []
    for group_id in group_ids:
        if not GUID_RE.fullmatch(str(group_id)):
            msg = f"group {group_id} is not a group ID (expected a GUID) — check config.yaml"
            act(msg)
            issues.append(msg)
            continue
        try:
            group = client.get_group(
                group_id, "displayName,groupTypes,mailEnabled,securityEnabled,mail"
            )
        except GraphError as exc:
            msg = f"could not look up group {group_id}: {exc}"
            act(msg)
            issues.append(msg)
            continue
        if group is None:
            msg = f"group {group_id} not found — check config.yaml"
            act(msg)
            issues.append(msg)
            continue
        label = group.get("displayName") or group_id
        unified = "Unified" in (group.get("groupTypes") or [])
        if group.get("mailEnabled") and not unified:
            # Classic Exchange groups (distribution lists and mail-enabled
            # security groups) are read-only through the Graph API — their
            # membership lives in Exchange. Joined via Exchange Online
            # PowerShell behind --join-dls, otherwise printed as paste-ready
            # commands. The SMTP address is the identity Exchange resolves
            # unambiguously; the object ID is only a fallback.
            pending_dls.append((group.get("mail") or group_id, label))
            continue
        if dry:
            act(f"[dry-run] would add to group: {label}")
            continue
        try:
            client.add_group_member(group_id, user_id)
            act(f"added to group: {label}")
        except GraphError as exc:
            # "already a member" comes back as Request_BadRequest, the same
            # code as a malformed request, so the message text has to do.
            if exc.status == 400 and "already exist" in str(exc):
                act(f"already in group: {label}")
            else:
                msg = f"could not add to {label}: {exc}"
                act(msg)
                issues.append(msg)

    if pending_dls:
        labels = ", ".join(label for _, label in pending_dls)
        if join_dls and upn:
            if dry:
                act(
                    f"[dry-run] would join {len(pending_dls)} distribution "
                    f"list(s) via Exchange Online PowerShell, signed in as you: {labels}"
                )
            else:
                try:
                    issues += join_distribution_lists(upn, pending_dls)
                except ProvisionError as exc:
                    # No PowerShell, or the session timed out: nothing was
                    # joined, so the paste-ready commands are the fallback.
                    act(str(exc))
                    issues.append(str(exc))
                    print_dl_joins(upn, pending_dls)
        else:
            # Paste-ready commands beat a per-run sign-in: connect once per
            # day, then each hire's joins are a two-second paste. (The
            # admin center's Assign memberships panel works too.)
            print_dl_joins(upn, pending_dls)
    return issues


# The single-quote characters PowerShell accepts as string delimiters: the
# ASCII apostrophe and the typographic ones (U+2018 to U+201B), which it
# treats as ordinary quotes. Any of them inside a literal must be doubled.
PS_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def ps_quote(value):
    """Return value as a single-quoted PowerShell string literal.

    Every value the tool hands to Exchange Online PowerShell — SMTP
    addresses, UPNs, a temp-file path — goes through here, so nothing can
    close the literal early and run as code. Inside '...' the only special
    characters are the quote delimiters themselves, and a doubled quote
    stays literal; the same rule covers the typographic quotes.
    """
    text = str(value)
    for quote_char in PS_QUOTES:
        text = text.replace(quote_char, quote_char * 2)
    return f"'{text}'"


def print_dl_joins(upn, dls):
    """Print paste-ready Add-DistributionGroupMember lines for an Exchange
    Online PowerShell window (Connect-ExchangeOnline once, reuse the session)."""
    act(
        f"{len(dls)} distribution list join(s) printed below — paste into an "
        "Exchange Online PowerShell window (Connect-ExchangeOnline once, then "
        "reuse the session)"
    )
    member = ps_quote(upn or "<upn>")
    for identity, label in dls:
        print(
            f"    Add-DistributionGroupMember -Identity {ps_quote(identity)} "
            f"-Member {member}  # {label}"
        )


def reset_mfa(client, user_id, dry):
    """Remove the account's registered MFA methods (previous holder's phone,
    Authenticator, security keys) so the next owner enrolls fresh.

    Used by reuse only: a terminated account is disabled outright, so its
    registrations are left untouched. Returns a list of issues. Anything
    that leaves a previous holder's method in place — a missing permission,
    a method type this tool can't delete, a failed delete — is an issue,
    because the new hire's MFA prompts would otherwise reach the old
    holder's phone.
    """
    try:
        methods = client.list_auth_methods(user_id)
    except GraphError as exc:
        if exc.status == 403:
            msg = (
                "mfa not reset — needs the UserAuthenticationMethod.ReadWrite.All "
                "application permission (admin-consented); remove the previous "
                "holder's methods in the admin center (user → Authentication methods)"
            )
            act(msg)
            return [msg]
        msg = f"mfa not reset — could not read the account's authentication methods: {exc}"
        act(msg)
        return [msg]

    issues = []
    removable = [m for m in methods if m.get("@odata.type") in AUTH_METHOD_PATHS]
    for method in methods:
        kind = method.get("@odata.type")
        if kind in AUTH_METHOD_PATHS or kind == PASSWORD_METHOD_TYPE:
            continue
        label = (kind or "unknown").split(".")[-1].removesuffix("AuthenticationMethod")
        msg = (
            f"mfa method {label} left in place — this tool can't remove that "
            "type; remove it in the admin center (user → Authentication methods)"
        )
        act(msg)
        issues.append(msg)
    if not removable:
        act("no registered mfa methods to remove")
        return issues
    if dry:
        act(f"[dry-run] would remove {len(removable)} registered mfa method(s)")
        return issues

    for method in removable:
        path = AUTH_METHOD_PATHS[method["@odata.type"]]
        label = path.removesuffix("Methods")
        try:
            client.delete_auth_method(user_id, path, method["id"])
            act(f"removed mfa method: {label}")
        except GraphError as exc:
            msg = f"could not remove mfa method {label}: {exc}"
            act(msg)
            issues.append(msg)
    return issues


def review_memberships(client, user_id, hire, config):
    """List what a reused account still carries beyond the hire's groups.

    reuse only ever adds memberships, so whatever the previous holder had —
    groups tied to another title, anything added by hand for that person,
    directory roles — would otherwise pass silently to the new hire. Every
    group outside groups_for() is printed for review (kept, since some may
    be intended), and an inherited directory role counts as an issue.
    Returns the issues.
    """
    expected = {str(group_id).lower() for group_id in groups_for(hire, config)}
    try:
        groups = client.get_member_groups(user_id)
        roles = client.get_member_roles(user_id)
    except GraphError as exc:
        msg = f"could not review the account's existing memberships — {exc}"
        act(msg)
        return [msg]

    extras = [g for g in groups if str(g.get("id")).lower() not in expected]
    if extras:
        act(
            f"review — {len(extras)} membership(s) kept from the previous holder "
            "that config.yaml doesn't map to this title or property:"
        )
        for group in extras:
            label = group.get("displayName") or group.get("id")
            kind = group_kind(group)
            how = {
                "exchange": "distribution list — Remove-DistributionGroupMember in Exchange Online PowerShell",
                "dynamic": "dynamic group — membership follows attributes",
            }.get(kind, "remove in the admin center if the new hire shouldn't have it")
            act(f"  still a member of {label} ({how})")
    issues = []
    for role in roles:
        label = role.get("displayName") or role.get("id")
        msg = (
            f"directory role {label} inherited from the previous holder — remove it "
            "in the Entra admin center (Roles and administrators) unless the new "
            "hire needs it"
        )
        act(msg)
        issues.append(msg)
    return issues


def role_alias_note(client, hire, config, upn):
    """Suggest a personal email alias for role-format accounts.

    A UPN like manager536@ still belongs to a person, so mail should also
    reach them at {first initial}{last name}@. Graph can't write Exchange
    aliases (proxyAddresses is read-only), so the tool picks the first free
    personal address and prints it as a manual step.
    """
    if role_number(upn.split("@", 1)[0], config) is None:
        return
    try:
        alias, in_place = pick_address(client, hire, config, own=upn)
    except ProvisionError:
        return
    if in_place:
        act(f"email alias {alias} is already in place for {upn}")
        return
    act(
        f"manual step — add {alias} as an email alias for {upn} "
        "(admin center → user → Manage username and aliases; the Graph API can't set aliases)"
    )


def checklist(hire):
    """Reminder list of the non-M365 platforms marked yes on the form."""
    platforms = hire.get("platforms")
    if not isinstance(platforms, dict):
        return
    needed = [str(name) for name, wanted in platforms.items() if wanted]
    if needed:
        act("manual checklist — accounts still to create: " + ", ".join(needed))


def cf_html(fragment):
    """Wrap an HTML fragment in the clipboard's CF_HTML format.

    CF_HTML is the fragment plus a fixed header of 10-digit BYTE offsets
    into the UTF-8 payload, so the offsets are computed on encoded lengths.
    """
    header = (
        "Version:0.9\r\nStartHTML:{:010d}\r\nEndHTML:{:010d}\r\n"
        "StartFragment:{:010d}\r\nEndFragment:{:010d}\r\n"
    )
    prefix = "<html><body><!--StartFragment-->"
    suffix = "<!--EndFragment--></body></html>"
    header_len = len(header.format(0, 0, 0, 0))
    start_frag = header_len + len(prefix.encode("utf-8"))
    end_frag = start_frag + len(fragment.encode("utf-8"))
    end_html = end_frag + len(suffix.encode("utf-8"))
    return (
        header.format(header_len, end_html, start_frag, end_frag)
        + prefix + fragment + suffix
    ).encode("utf-8")


def draft_body_html(body):
    """The draft body as an HTML fragment with clickable links."""
    linked = re.sub(
        r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', html.escape(body)
    )
    return (
        '<div style="font-family:Calibri, Arial, sans-serif; font-size:11pt">'
        + linked.replace("\n", "<br>\n")
        + "</div>"
    )


def copy_draft_to_clipboard(body):
    """Put the draft body on the clipboard as rich text AND plain text.

    A URL pasted into Outlook as plain text stays plain — Outlook only
    links URLs as they are typed — so the clipboard gets an HTML version
    with a real hyperlink. The plain-text format goes on alongside it:
    a clipboard holding only HTML reads as empty to plain-text targets
    (and to clipboard history). On failure the printed draft is still
    there to copy by hand, so this never raises.
    """
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        return False
    fragment = draft_body_html(body)
    # Both formats travel over stdin as ASCII-safe JSON: nothing sensitive
    # lands on a command line or disk, and no console codepage can garble
    # it. The HTML goes as base64 of the exact UTF-8 bytes the CF_HTML
    # offsets were computed against.
    payload = json.dumps({
        "html64": base64.b64encode(cf_html(fragment)).decode("ascii"),
        "text": body.replace("\n", "\r\n"),
    })
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$j = [Console]::In.ReadToEnd() | ConvertFrom-Json; "
        "$ms = New-Object IO.MemoryStream(,[Convert]::FromBase64String($j.html64)); "
        "$do = New-Object Windows.Forms.DataObject; "
        "$do.SetData([Windows.Forms.DataFormats]::Html, $ms); "
        "$do.SetText($j.text); "
        "[Windows.Forms.Clipboard]::SetDataObject($do, $true)"
    )
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-Command", script],
            input=payload.encode("ascii"), capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def body_inner_html(document):
    """The content inside an HTML document's <body>, or the input as-is."""
    match = re.search(r"<body[^>]*>(.*)</body>", document, re.S | re.I)
    return match.group(1) if match else document


def load_signature():
    """The captured signature (HTML fragment, inline images), or (None, []).

    capture-signature fills the git-ignored signature\\ folder; until it
    has run, drafts simply go out with the template's own sign-off.
    """
    html_path = SIGNATURE_DIR / "signature.html"
    if not html_path.exists():
        return None, []
    fragment = body_inner_html(html_path.read_text(encoding="utf-8"))
    try:
        meta = json.loads((SIGNATURE_DIR / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = []
    attachments = [
        {**item, "path": SIGNATURE_DIR / item["file"]}
        for item in meta
        if (SIGNATURE_DIR / item.get("file", "")).exists()
    ]
    return fragment, attachments


def create_outlook_draft(to, cc, subject, body, attachments):
    """Create the login-info email as a draft in the operator's own mailbox.

    Uses the delegated Graph client (signs in as you; only your mailbox),
    so the draft shows up in Outlook's Drafts folder — new Outlook, web,
    and phone included — with the captured signature appended and the
    configured files attached. Nothing is sent: review and Send happen in
    Outlook, and deleting the draft discards it.

    Returns (webLink, warnings). The files are checked before the draft is
    created, so a bad path can't leave a half-built draft behind; once the
    draft exists, anything that fails to attach becomes a warning rather
    than an exception, since the draft is already there to be fixed up.
    """
    client = DelegatedGraphClient.from_env()
    signature, signature_files = load_signature()

    files, warnings = [], []
    for path in attachments or []:
        file = Path(path)
        if not file.exists():
            warnings.append(f"attachment not found: {path}")
            continue
        size = file.stat().st_size
        if size > ATTACHMENT_UPLOAD_LIMIT:
            warnings.append(
                f"attachment skipped — {size // (1024 * 1024)} MB is over Outlook's "
                f"150 MB limit: {path}"
            )
            continue
        files.append(file)

    content = "<html><body>" + draft_body_html(body)
    if signature:
        content += signature
    content += "</body></html>"

    payload = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": content},
        "toRecipients": [{"emailAddress": {"address": to}}],
    }
    if cc:
        payload["ccRecipients"] = [
            {"emailAddress": {"address": address.strip()}}
            for address in re.split(r"[;,]", cc) if address.strip()
        ]
    message = client.create_draft(payload)

    for file in files:
        try:
            client.add_file_attachment(message["id"], file.name, file.read_bytes())
        except (OSError, GraphError) as exc:
            warnings.append(f"could not attach {file.name}: {exc}")
    for item in signature_files:
        # Re-attach the signature's images exactly as Outlook stored them —
        # same contentId the HTML references — so the logo renders inline.
        name = item.get("name") or item["file"]
        try:
            client.add_file_attachment(
                message["id"], name, item["path"].read_bytes(),
                content_type=item.get("contentType"),
                content_id=item.get("contentId"),
                is_inline=bool(item.get("isInline", True)),
            )
        except (OSError, GraphError) as exc:
            warnings.append(f"could not attach signature image {name}: {exc}")
    return message.get("webLink"), warnings


def email_draft(hire, display_name, upn, password, config=None, open_draft=False, dry=False):
    """Print the login-info email and put its body on the clipboard.

    The wording lives in email_template.txt (git-ignored, so it can carry
    company-specific text), falling back to the committed
    email_template.example.txt. Placeholders: {name}, {first}, {last},
    {username}, {password}; the first line is the subject (an optional
    "Subject:" label is stripped).

    The password is printed once and this tool writes it to no file of its
    own — but it travels with the draft. The body goes to the clipboard as
    rich text, and with open_draft the whole email (recipients, subject,
    body, config.yaml's email_attachments, the captured signature) is saved
    through Graph into the operator's own Outlook Drafts folder — no compose
    window opens — where it holds the password until it is sent or deleted.
    A dry run prints the draft with a placeholder password and does neither.
    """
    to = hire.get("login_info_email")
    if not to:
        return
    cc = hire.get("rpm_email") if hire.get("copy_rpm") else None

    source = next(
        (name for name in ("email_template.txt", "email_template.example.txt")
         if (BASE_DIR / name).exists()),
        None,
    )
    if source is None:
        act("email draft skipped — no email_template.txt found")
        return
    template = (BASE_DIR / source).read_text(encoding="utf-8")
    try:
        rendered = template.format(
            name=display_name,
            first=hire["first_name"],
            last=hire["last_name"],
            username=upn,
            password=password or "(generated at the real run)",
        )
    except (KeyError, IndexError, ValueError) as exc:
        raise ProvisionError(
            f"{source} has a placeholder problem ({exc}) — allowed: "
            "{name}, {first}, {last}, {username}, {password}"
        ) from exc

    print("\n--- login-info email draft (not sent — you review and send it) ---")
    print(f"To: {to}")
    if cc:
        print(f"Cc: {cc}")
    print(rendered.rstrip())
    print("--- end draft ---")

    if dry:
        # A rehearsal must not touch the clipboard or, with --open-draft,
        # sign in and write a real draft — those are the writes it rehearses.
        act("[dry-run] would copy the body, real password included, to the clipboard")
        if open_draft:
            act(
                "[dry-run] would create the Outlook draft in your Drafts folder "
                "(signing in as you, with config.yaml's email_attachments and "
                "your captured signature)"
            )
        return

    # First template line is the subject — with or without a "Subject:"
    # label, which the example template carries for readability; the
    # clipboard gets just the body.
    parts = rendered.rstrip().split("\n", 1)
    subject = re.sub(r"^subject:\s*", "", parts[0].strip(), flags=re.IGNORECASE)
    body = parts[1].lstrip("\n") if len(parts) > 1 else parts[0]
    if copy_draft_to_clipboard(body):
        print(
            "  (body — temporary password included — copied to the clipboard as rich "
            "text; paste into Outlook and the link stays clickable. Clipboard history "
            "or a synced clipboard keeps that copy until it is cleared or overwritten.)"
        )
    else:
        print("  (clipboard copy unavailable — after pasting in Outlook, click at the end of the link and press Enter to make it clickable)")
    audit(f"login-info email drafted for {upn}" + (" (cc RPM)" if cc else ""))

    if open_draft:
        attachments = (config or {}).get("email_attachments") or []
        try:
            web_link, warnings = create_outlook_draft(to, cc, subject, body, attachments)
        except (ConfigError, GraphError) as exc:
            act(f"could not create the Outlook draft — {exc}")
            act("the printed draft and clipboard copy still stand")
        else:
            for warning in warnings:
                act(f"outlook draft: {warning}")
            if warnings:
                act(
                    "draft created but incomplete — it is in your Outlook Drafts folder "
                    "without the item(s) above; add them there before sending"
                )
            else:
                act(
                    "draft created in your Outlook Drafts folder — it holds the temporary "
                    "password until you send or delete it; review it and click Send yourself"
                )
            if web_link:
                print(f"  open it directly: {web_link}")


def cmd_list_users(args):
    client = GraphClient.from_env()
    users = client.list_users()
    if not users:
        print("No users found in the tenant.")
        return

    print(f"{len(users)} user(s) in tenant:\n")
    for user in users:
        print_user(user)


def cmd_discover(args):
    config = load_config()
    client = GraphClient.from_env()

    numbers = property_numbers(args.target)
    if numbers and re.fullmatch(r"[\d\s/,+&-]+", args.target):
        # A property number — or a joined pair like 720/721 — checks each
        # role prefix at every number named.
        roles = (config.get("naming") or {}).get("roles") or []
        if not roles:
            raise ProvisionError(
                "no naming.roles in config.yaml — add the role-account prefixes "
                "to search by property number"
            )
        prefixes = [f"{role}{number}" for number in numbers for role in roles]
    else:
        prefixes = [args.target]

    # signInActivity needs AuditLog.Read.All plus Entra ID P1; degrade without it.
    sign_in_available = True
    found = False
    for prefix in prefixes:
        fields = USER_FIELDS + ",signInActivity" if sign_in_available else USER_FIELDS
        try:
            matches = client.find_users(prefix, fields)
        except GraphError as exc:
            if not sign_in_available or exc.status not in (400, 403):
                raise
            sign_in_available = False
            matches = client.find_users(prefix, USER_FIELDS)
        for user in matches:
            found = True
            print_user(user, last_sign_in(user))

    if not found:
        print(f"No accounts found for: {', '.join(prefixes)}")
        print("A fresh account is the likely path — run: python provision.py new")
    elif not sign_in_available:
        print("\n(last sign-in unavailable — needs AuditLog.Read.All and an Entra ID P1 license)")


def cmd_skus(args):
    client = GraphClient.from_env()
    try:
        skus = client.list_skus()
    except GraphError as exc:
        if exc.status == 403:
            raise ProvisionError(
                "listing licenses needs the LicenseAssignment.Read.All application "
                "permission (admin-consented)"
            ) from exc
        raise
    if not skus:
        print("No license SKUs in this tenant.")
        return
    print(f"{len(skus)} SKU(s):\n")
    for sku in skus:
        enabled = (sku.get("prepaidUnits") or {}).get("enabled", 0)
        used = sku.get("consumedUnits", 0)
        part = sku.get("skuPartNumber") or "?"
        print(f"  {part:<32}  {sku.get('skuId')}  ({used}/{enabled} used)")


def cmd_new(args):
    config = load_config()
    hire = enrich_from_property(apply_corporate_title(load_hire(), config), config)
    client = GraphClient.from_env()
    dry = args.dry_run
    announce_tenant(client, config)
    if args.upn:
        # An explicit UPN is a decision, not a starting point — never
        # silently substitute a different one for it.
        domain = tenant_domain(config)
        upn = args.upn if "@" in args.upn else f"{args.upn}@{domain}"
        existing = client.get_user(upn, USER_FIELDS)
        if existing:
            print(f"{upn} already exists:")
            print_user(existing)
            raise ProvisionError("that UPN is taken — pick another with --upn")
    else:
        existing = recent_account_for(client, hire)
        if existing:
            when = (existing.get("createdDateTime") or "").replace("T", " ")[:16]
            local = (existing.get("userPrincipalName") or "").split("@", 1)[0]
            raise ProvisionError(
                f"an account for {hire['first_name']} {hire['last_name']} already "
                f"exists, created {when} UTC: {existing.get('userPrincipalName')}. "
                "If hire.yaml still holds the last hire you processed, update it "
                "for the next one. If an earlier run of new was interrupted before "
                "it finished, complete it with: python provision.py reuse --upn "
                f"{local} --yes --force (same name, so the rename is a no-op). If "
                "this is a different person with the same name, pass --upn to "
                "create another account."
            )
        upn = pick_upn(client, hire, config)
    audit(f"new: {upn}{' (dry-run)' if dry else ''}")

    display_name = display_name_for(hire, config)
    if dry:
        act(f"[dry-run] would create {display_name} ({upn}) with a temporary must-change password")
        password = None
        user_id = None
    else:
        password = temp_password()
        payload = {
            "accountEnabled": True,
            "displayName": display_name,
            "givenName": hire["first_name"],
            "surname": hire["last_name"],
            "userPrincipalName": upn,
            "mailNickname": upn.split("@", 1)[0],
            "usageLocation": (config.get("tenant") or {}).get("usage_location", "US"),
            "passwordProfile": {
                "password": password,
                "forceChangePasswordNextSignIn": True,
            },
        }
        if hire.get("title"):
            payload["jobTitle"] = hire["title"]
        if hire.get("property_name"):
            payload["officeLocation"] = hire["property_name"]
        if property_numbers(hire.get("property_number")):
            payload["department"] = property_label(hire["property_number"])

        try:
            created = client.create_user(payload)
        except GraphError as exc:
            # A duplicate UPN is reported as Request_BadRequest, no more
            # specific code, so the message text is matched here.
            if exc.status == 400 and "userPrincipalName already exists" in str(exc):
                # The pre-check can miss an account created seconds ago — the
                # directory lags a little before new UPNs are readable.
                raise ProvisionError(
                    f"{upn} already exists — if an earlier run just created it, "
                    "finish that account with: python provision.py reuse --upn "
                    f"{upn.split('@', 1)[0]} --yes --force; otherwise pick another "
                    "UPN with --upn"
                ) from exc
            raise
        act(f"created {display_name} ({created.get('userPrincipalName', upn)})")
        print(f"  temp password: {password}  (must change at first sign-in)")
        user_id = created["id"]

    issues = provision_extras(
        client, config, hire, user_id, dry, upn=upn, join_dls=args.join_dls
    )
    role_alias_note(client, hire, config, upn)
    checklist(hire)
    email_draft(
        hire, f"{hire['first_name']} {hire['last_name']}", upn, password,
        config=config, open_draft=args.open_draft, dry=dry,
    )
    if issues:
        raise ProvisionError("completed with issues: " + "; ".join(issues))


def cmd_reuse(args):
    config = load_config()
    hire = enrich_from_property(apply_corporate_title(load_hire(), config), config)
    client = GraphClient.from_env()
    dry = args.dry_run
    announce_tenant(client, config)

    target = args.upn or hire.get("reuse_upn")
    if not target:
        raise ProvisionError(
            "reuse needs the role account — set reuse_upn in hire.yaml or pass --upn"
        )
    domain = tenant_domain(config, required=False)
    upn = target if "@" in target or not domain else f"{target}@{domain}"
    audit(f"reuse: {upn}{' (dry-run)' if dry else ''}")

    user = get_user_with_sign_in(client, upn, USER_FIELDS + ",assignedLicenses")
    if not user:
        raise ProvisionError(f"{upn} not found — run discover first to see what exists")
    held_licenses = [lic.get("skuId") for lic in user.get("assignedLicenses") or []]

    display_name = display_name_for(hire, config)
    print(f"Reusing {upn}:")
    print_user(user, last_sign_in(user))
    print(
        "  plan: reset the password, revoke sessions, wipe registered MFA methods, "
        f"rename to {display_name}, enable the account (only if the MFA wipe "
        "completes), then license and groups"
    )
    concerns = reuse_concerns(upn, user, hire, config)
    for concern in concerns:
        print(f"  warning: {concern}")
    if not dry:
        if not args.yes:
            print("  nothing done — re-run with --yes to hand this account over")
            audit("reuse: preview only, nothing changed")
            return
        if concerns and not args.force:
            raise ProvisionError(
                "refusing to reuse this account — " + "; ".join(concerns)
                + ". Re-run with --force if this is really the account to hand over."
            )

    if dry:
        act("[dry-run] would reset the password and revoke sessions")
        password = None
    else:
        # Lock the departed employee out first: new password, then kill
        # sessions. If the password step is denied, nothing has changed yet.
        password = temp_password()
        try:
            client.update_user(user["id"], {
                "passwordProfile": {
                    "password": password,
                    "forceChangePasswordNextSignIn": True,
                },
            })
        except GraphError as exc:
            if exc.status == 403:
                raise ProvisionError(
                    "password reset was denied — app-only password changes need "
                    "both the User-PasswordProfile.ReadWrite.All application "
                    "permission (admin-consented) and the User Administrator "
                    "directory role assigned to the app; User.ReadWrite.All alone "
                    "doesn't cover them. If the app has both, the target holds an "
                    "admin role that User Administrator can't reset. Nothing was "
                    "changed."
                ) from exc
            raise
        # Each write is logged — and the password shown — the moment it
        # lands, so a failure one step later can't leave a reset password
        # that nobody saw and no log line admits to.
        act("password reset to a temporary must-change password")
        print(f"  temp password: {password}  (must change at first sign-in)")
        client.revoke_sessions(user["id"])
        act("sessions revoked")

    # Wipe the previous holder's MFA registrations while the account is
    # still locked out — once it is enabled, any method still registered
    # would answer the new hire's MFA prompts on the old holder's phone.
    issues = reset_mfa(client, user["id"], dry)
    # Anything left registered keeps the account from being enabled by this
    # run: the rename and the rest still happen, accountEnabled is not sent.
    mfa_cleared = not issues

    changes = {
        "displayName": display_name,
        "givenName": hire["first_name"],
        "surname": hire["last_name"],
        # assignLicense requires a usageLocation; older role accounts may lack one
        "usageLocation": (config.get("tenant") or {}).get("usage_location", "US"),
    }
    if hire.get("title"):
        changes["jobTitle"] = hire["title"]
    if hire.get("property_name"):
        # Same stamp as new: a reused account may be moving to a renamed
        # or joined property, so its old Office value must not linger.
        changes["officeLocation"] = hire["property_name"]
    if property_numbers(hire.get("property_number")):
        changes["department"] = property_label(hire["property_number"])
    if mfa_cleared:
        changes["accountEnabled"] = True
    if dry:
        act(
            f"[dry-run] would rename to {display_name}, stamp title, office and "
            "department, and "
            + ("enable the account" if mfa_cleared
               else "NOT enable the account (the MFA wipe above would be incomplete)")
        )
    else:
        client.update_user(user["id"], changes)
        if mfa_cleared:
            act(f"now: {display_name} — renamed and enabled")
        else:
            if user.get("accountEnabled"):
                # It was enabled coming in (--force) and nothing here turned
                # it off: say so, since "not enabled" would be false comfort.
                msg = (
                    "account is STILL ENABLED with the previous holder's MFA methods "
                    "registered — the MFA wipe above was incomplete; disable the "
                    "account or clear the methods now (admin center → user → "
                    "Authentication methods), then re-run reuse"
                )
            else:
                msg = (
                    "account not enabled — the MFA wipe above was incomplete; clear the "
                    "previous holder's methods (admin center → user → Authentication "
                    "methods), then re-run reuse or enable the account by hand"
                )
            act(f"now: {display_name} — renamed")
            act(msg)
            issues.append(msg)
        print("  mailbox history stays with the role account.")

    issues += provision_extras(
        client, config, hire, user["id"], dry, upn=upn, join_dls=args.join_dls,
        held_licenses=held_licenses,
    )
    issues += review_memberships(client, user["id"], hire, config)
    role_alias_note(client, hire, config, upn)
    checklist(hire)
    if dry or mfa_cleared:
        email_draft(
            hire, f"{hire['first_name']} {hire['last_name']}", upn, password,
            config=config, open_draft=args.open_draft, dry=dry,
        )
    else:
        # The hire can't use the account yet, so nothing goes on the
        # clipboard or into Drafts for someone to send by habit.
        act(
            "login-info email not drafted — the handover isn't finished; re-run "
            "reuse once the MFA methods are cleared (it sets a fresh password)"
        )
    if issues:
        raise ProvisionError("completed with issues: " + "; ".join(issues))


def exchange_shell(body):
    """Run commands inside an Exchange Online PowerShell session.

    Membership of classic distribution lists and mailbox type are Exchange
    settings the Graph API can't write, so those steps shell out to the
    ExchangeOnlineManagement module — one of the two ways the tool acts as
    the signed-in operator rather than the app registration (the other is
    DelegatedGraphClient, for the mailbox features), and always behind an
    opt-in flag. The operator needs an Exchange admin (or recipient
    management) role.

    Sign-in depends on which PowerShell is installed. PowerShell 7 gets the
    device-code flow: pure text, works in any terminal. Windows PowerShell
    5.1 signs in through the Windows account broker, which needs a real
    console window to attach to — an editor's pseudo-console hangs it, and
    the module's -DisableWAM fallback is a legacy browser control that
    sign-in pages reject — so the session gets a console window of its own.
    Output is never captured; callers needing per-step results have the
    script write them to a file.
    """
    pwsh = shutil.which("pwsh")
    powershell = shutil.which("powershell")
    if pwsh:
        shell, flags = pwsh, 0
        connect = "Connect-ExchangeOnline -Device -ShowBanner:$false -ShowProgress:$false"
        on_error = ""
        print(
            "  opening Exchange Online PowerShell — a device code will print below; "
            "enter it at the URL shown and the run continues"
        )
    elif powershell:
        shell, flags = powershell, getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        connect = "Connect-ExchangeOnline -ShowBanner:$false -ShowProgress:$false"
        # The window closes on exit; hold it open on failure so the error is readable.
        on_error = "Write-Host 'Exchange step failed - press Enter to close'; Read-Host | Out-Null; "
        print(
            "  opening Exchange Online PowerShell in its own window — complete the "
            "sign-in there; this run continues when it finishes"
        )
    else:
        raise ProvisionError("no PowerShell found — Exchange steps need it")
    script = (
        "try { Import-Module ExchangeOnlineManagement -ErrorAction Stop; "
        + connect + "; " + body + " } "
        "catch { Write-Host $_ -ForegroundColor Red; " + on_error + "exit 1 } "
        "finally { Disconnect-ExchangeOnline -Confirm:$false -ErrorAction SilentlyContinue }"
    )
    sys.stdout.flush()
    try:
        return subprocess.run(
            [shell, "-NoProfile", "-Command", script], timeout=600, creationflags=flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProvisionError(
            "Exchange Online PowerShell timed out — complete the sign-in "
            "prompt, or do the step manually in the admin center"
        ) from exc


def convert_mailbox_shared(upn):
    """Convert the account's mailbox to a shared mailbox (terminate's
    opt-in --convert-shared).

    Also turns on both "Manage sent items" copies — mail sent as the
    mailbox and mail sent on its behalf land in its own Sent Items — so
    whoever inherits the shared mailbox keeps a complete record.
    """
    quoted = ps_quote(upn)
    result = exchange_shell(
        f"Set-Mailbox -Identity {quoted} -Type Shared -ErrorAction Stop; "
        f"Set-Mailbox -Identity {quoted} -MessageCopyForSentAsEnabled $true "
        "-MessageCopyForSendOnBehalfEnabled $true -ErrorAction Stop"
    )
    if result.returncode != 0:
        raise ProvisionError(
            "mailbox conversion failed — see the Exchange output above (is the "
            "ExchangeOnlineManagement module installed, and do you hold an "
            "Exchange admin role?)"
        )


def join_distribution_lists(upn, dls):
    """Add the account to classic distribution lists (new/reuse's opt-in
    --join-dls), all in one Exchange session.

    dls is a list of (identity, label) pairs where identity is the group's
    SMTP address — the identity Exchange resolves unambiguously — with the
    object ID as a fallback. Already-a-member counts as joined. Per-list
    results come back through a temp file, since the session's console
    output is left visible for the sign-in. Returns a list of issues; each
    outcome is reported through act().
    """
    quoted_upn = ps_quote(upn)
    handle, results_path = tempfile.mkstemp(prefix="provision-dls-", suffix=".txt")
    os.close(handle)
    quoted_path = ps_quote(results_path)

    def clause(gid):
        # Every value lands inside a single-quoted PowerShell string (see
        # ps_quote): an apostrophe is legal in an SMTP address
        # (o'brien-team@...) and is doubled to stay literal. PowerShell
        # un-doubles it when writing the results file, so the markers read
        # back below still carry the address exactly as configured.
        return (
            f"try {{ Add-DistributionGroupMember -Identity {ps_quote(gid)} "
            f"-Member {quoted_upn} -ErrorAction Stop; "
            f"Add-Content -Path {quoted_path} -Value {ps_quote(f'JOINED {gid}')} -Encoding utf8 }} "
            # Exchange gives no error code here; its English message text
            # is the only way to tell "already a member" from a failure.
            f"catch {{ if (\"$_\" -match 'already a member') "
            f"{{ Add-Content -Path {quoted_path} -Value {ps_quote(f'JOINED {gid}')} -Encoding utf8 }} else "
            f"{{ Add-Content -Path {quoted_path} -Value ({ps_quote(f'FAILED {gid} ')} + $_) -Encoding utf8 }} }}"
        )

    body = "; ".join(clause(gid) for gid, _ in dls)
    try:
        result = exchange_shell(body)
        try:
            # Windows PowerShell 5.1 writes ANSI unless told otherwise, and
            # with -Encoding utf8 it may lead with a BOM (utf-8-sig drops it).
            # An Exchange error message in another code page must not hide
            # the JOINED/FAILED markers, so undecodable bytes are replaced.
            out = Path(results_path).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            out = ""
    finally:
        try:
            os.remove(results_path)
        except OSError:
            pass

    if "JOINED" not in out and "FAILED" not in out:
        msg = (
            "distribution list joins failed — see the Exchange output "
            f"(exit code {result.returncode}; is the ExchangeOnlineManagement "
            "module installed, and do you hold an Exchange admin or recipient "
            "management role?)"
        )
        act(msg)
        print_dl_joins(upn, dls)  # so the hire can still be finished by hand
        return [msg]

    issues = []
    failed = []
    for gid, label in dls:
        if f"JOINED {gid}" in out:
            act(f"added to distribution list: {label}")
            continue
        line = next(
            (ln for ln in out.splitlines() if ln.startswith(f"FAILED {gid}")), ""
        )
        detail = line.partition(f"FAILED {gid}")[2].strip() or "unknown error"
        msg = f"could not add to {label}: {detail}"
        act(msg)
        issues.append(msg)
        failed.append((gid, label))
    if failed:
        print_dl_joins(upn, failed)
    return issues


def normalize_signature_image(data, content_type, name):
    """Convert a WebP signature image to PNG. Returns (data, type, name).

    Outlook serves signature images re-compressed as WebP (even under a
    .png name), and its own clients then render the cid-attached WebP as a
    broken image. PNG displays everywhere, so convert at capture time.
    """
    if not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return data, content_type, name
    try:
        from PIL import Image
    except ImportError:
        print("  (a WebP signature image was kept as-is — pip install pillow "
              "and re-run capture-signature if it shows as broken)")
        return data, content_type, name
    buffer = io.BytesIO()
    Image.open(io.BytesIO(data)).save(buffer, "PNG")
    stem = name.rsplit(".", 1)[0] or "image"
    return buffer.getvalue(), "image/png", stem + ".png"


def cmd_capture_signature(args):
    """Save the operator's Outlook signature for use in generated drafts.

    New Outlook keeps signatures in the cloud with no supported read API,
    and it only inserts them into mail composed in the client — so the
    operator composes one draft (the signature inserts itself), subjects it
    "signature-capture", saves it, and this command copies its HTML and
    inline images into the git-ignored signature\\ folder.
    """
    client = DelegatedGraphClient.from_env()
    drafts = client.find_drafts("signature-capture")
    if not drafts:
        raise ProvisionError(
            "no draft with subject 'signature-capture' found — in Outlook, start "
            "a new email (your signature inserts itself), leave the rest empty, "
            "set that exact subject, save it as a draft, and re-run this"
        )
    drafts.sort(key=lambda d: d.get("lastModifiedDateTime") or "", reverse=True)
    message = client.get_message(drafts[0]["id"], select="id,body")
    content = (message.get("body") or {}).get("content") or ""
    if not content.strip():
        raise ProvisionError("the signature-capture draft has an empty body")

    SIGNATURE_DIR.mkdir(exist_ok=True)
    (SIGNATURE_DIR / "signature.html").write_text(content, encoding="utf-8")
    referenced = set(re.findall(r"cid:([^\"'>\s]+)", content))
    meta = []
    for index, attachment in enumerate(client.get_attachments(drafts[0]["id"])):
        if attachment.get("@odata.type") != "#microsoft.graph.fileAttachment":
            continue
        content_id = attachment.get("contentId")
        if referenced and content_id not in referenced:
            continue  # not part of the signature's visible HTML
        data = base64.b64decode(attachment["contentBytes"])
        data, content_type, name = normalize_signature_image(
            data,
            attachment.get("contentType"),
            attachment.get("name") or f"image{index}",
        )
        filename = f"{index:02d}_" + re.sub(r"[^A-Za-z0-9._-]", "_", name)
        (SIGNATURE_DIR / filename).write_bytes(data)
        meta.append({
            "file": filename,
            "name": name,
            "contentType": content_type,
            "contentId": content_id,
            "isInline": bool(attachment.get("isInline")),
        })
    (SIGNATURE_DIR / "meta.json").write_text(
        json.dumps(meta, indent=2), encoding="utf-8"
    )
    act(f"signature captured — {len(meta)} inline image(s), saved under signature\\ (git-ignored)")
    print("  you can delete the signature-capture draft in Outlook now.")
    print("  if email_template.txt still ends with your typed-out signature, trim it")
    print("  back to the sign-off line so the draft doesn't carry it twice.")


def cmd_sign_out(args):
    """Delete the cached delegated sign-in so the next --open-draft or
    capture-signature prompts for a fresh device-code sign-in."""
    removed = forget_sign_in()
    if removed:
        act("cached delegated sign-in deleted — the next mailbox step will prompt again")
        for path in removed:
            print(f"    removed {path}")
    else:
        print("no cached delegated sign-in found")


def split_licenses(user):
    """(directly assigned skuIds, group-inherited skuIds) for an account.

    assignedLicenses lists inherited (group-based) licenses alongside direct
    ones without saying which is which, and an inherited license can't be
    removed from the user — the whole assignLicense call fails. The
    licenseAssignmentStates property tells them apart: assignedByGroup is
    null for a direct assignment. Without that property every license
    counts as direct.
    """
    assigned = [lic["skuId"] for lic in user.get("assignedLicenses") or []]
    states = user.get("licenseAssignmentStates")
    if states is None:
        return assigned, []
    direct = {
        state.get("skuId") for state in states
        if state.get("skuId") and not state.get("assignedByGroup")
    }
    return (
        [sku for sku in assigned if sku in direct],
        [sku for sku in assigned if sku not in direct],
    )


def group_kind(group):
    """How a membership can be ended: "graph" (normal group, removable via
    Graph), "exchange" (distribution list or mail-enabled security group —
    Exchange-only), or "dynamic" (membership follows attributes; nothing
    to remove by hand)."""
    types = group.get("groupTypes") or []
    if "DynamicMembership" in types:
        return "dynamic"
    if group.get("mailEnabled") and "Unified" not in types:
        return "exchange"
    return "graph"


def cmd_terminate(args):
    config = load_config()
    client = GraphClient.from_env()
    dry = args.dry_run
    announce_tenant(client, config)
    domain = tenant_domain(config, required=False)
    upn = args.upn if "@" in args.upn or not domain else f"{args.upn}@{domain}"
    audit(f"terminate: {upn}{' (dry-run)' if dry else ''}")

    user = client.get_user(upn, USER_FIELDS + ",assignedLicenses,licenseAssignmentStates")
    if not user:
        raise ProvisionError(
            f"{upn} not found — note that accounts created moments ago can "
            "take a few seconds to become visible"
        )

    groups = client.get_member_groups(user["id"])
    roles = client.get_member_roles(user["id"])
    licenses, inherited = split_licenses(user)
    # A shared mailbox usually exists so that mail keeps arriving — its
    # group and distribution-list memberships stay put.
    keep_groups = args.convert_shared
    removable = [] if keep_groups else [g for g in groups if group_kind(g) == "graph"]
    exchange = [] if keep_groups else [g for g in groups if group_kind(g) == "exchange"]
    dynamic = [] if keep_groups else [g for g in groups if group_kind(g) == "dynamic"]

    def label(group):
        return group.get("displayName") or group["id"]

    def inherited_note():
        """Group-assigned licenses. Returns the follow-ups still open."""
        if not inherited:
            return []
        if keep_groups and dry:
            act(
                f"[dry-run] {len(inherited)} group-assigned license(s) would stay "
                "assigned — the group membership(s) that grant them are kept"
            )
            return []
        if keep_groups:
            msg = (
                f"{len(inherited)} group-assigned license(s) still assigned — the "
                "group membership(s) that grant them were kept; remove the account "
                "from the licensing group if the seat should be freed"
            )
            act(msg)
            return [msg]
        act(
            f"{len(inherited)} group-assigned license(s) not removed directly — "
            "they follow the group membership(s) that grant them"
        )
        return []

    def exchange_notes():
        """Memberships the tool can't end itself. Returns the follow-ups
        still open afterwards, so the run can exit 1 until they're done."""
        open_items = []
        for group in dynamic:
            act(f"{label(group)} is a dynamic group — membership follows attributes, nothing to remove")
        if exchange:
            act(
                f"{len(exchange)} distribution list removal(s) printed below — paste "
                "into an Exchange Online PowerShell window (Connect-ExchangeOnline once)"
            )
            member = ps_quote(upn)
            for group in exchange:
                identity = ps_quote(group.get("mail") or group["id"])
                print(
                    f"    Remove-DistributionGroupMember -Identity {identity} "
                    f"-Member {member} -Confirm:$false  # {label(group)}"
                )
            open_items.append(
                f"{len(exchange)} distribution list removal(s) still to paste into "
                "Exchange Online PowerShell"
            )
        for role in roles:
            # Roles outlive a disable: a re-enabled or reused account would
            # hold them again. Removing them needs a permission the app
            # deliberately lacks, so they are handed to the admin center.
            msg = (
                f"directory role {label(role)} stays assigned — remove it in the "
                "Entra admin center (Roles and administrators); this tool holds "
                "no role-management permission"
            )
            act(msg)
            open_items.append(msg)
        return open_items

    print("Terminating:")
    print_user(user)

    if dry:
        act("[dry-run] would disable the account and revoke every session")
        if args.convert_shared:
            act(
                "[dry-run] would convert the mailbox to shared and turn on both "
                "sent-items copies (Exchange Online PowerShell, signed in as you)"
            )
            act(f"[dry-run] would keep all {len(groups)} group/list membership(s) — a shared mailbox keeps receiving their mail")
        for group in removable:
            act(f"[dry-run] would remove from group: {label(group)}")
        exchange_notes()
        if licenses:
            act(f"[dry-run] would remove {len(licenses)} license(s)")
        else:
            act("no licenses to remove")
        inherited_note()
        if not args.convert_shared:
            print("  manual step if mail must be retained: convert the mailbox to shared (Exchange admin center)")
        return

    if keep_groups:
        group_plan = f"keep all {len(groups)} group/list membership(s)"
    else:
        group_plan = f"remove {len(removable)} group membership(s)"
        if exchange:
            group_plan += f" (+{len(exchange)} distribution list(s) as paste-ready commands)"
    if roles:
        group_plan += f", {len(roles)} directory role(s) to remove by hand"
    print(
        f"  plan: disable account, revoke sessions,"
        f"{' convert the mailbox to shared,' if args.convert_shared else ''} "
        f"{group_plan}, remove {len(licenses)} license(s)"
        + (
            f" ({len(inherited)} group-assigned "
            f"{'stay with the kept memberships' if keep_groups else 'follow the memberships'})"
            if inherited else ""
        )
    )
    if not args.yes:
        # The documented preview path, not a failure: exit 0 and no error
        # line in the log, so a script or a reader can tell the two apart.
        print("  nothing done — re-run with --yes to offboard this account")
        audit("terminate: preview only, nothing changed")
        return

    # Lock out first, then clean up — logging each write as it lands, so a
    # failed revocation can't hide the disable that already happened.
    client.update_user(user["id"], {"accountEnabled": False})
    act("account disabled")
    client.revoke_sessions(user["id"])
    act("sessions revoked")

    issues = []
    converted = not args.convert_shared  # nothing to wait on when not asked for
    if args.convert_shared:
        # Convert while the mailbox is still licensed; a shared mailbox under
        # 50GB then needs no license of its own.
        try:
            convert_mailbox_shared(upn)
            act("mailbox converted to shared — sent-as and send-on-behalf copies enabled")
            converted = True
        except ProvisionError as exc:
            act(str(exc))
            issues.append(str(exc))
        act(f"kept all {len(groups)} group/list membership(s) — the shared mailbox keeps receiving their mail")

    for group in removable:
        try:
            client.remove_group_member(group["id"], user["id"])
            act(f"removed from group: {label(group)}")
        except GraphError as exc:
            msg = f"could not remove from {label(group)}: {exc}"
            act(msg)
            issues.append(msg)
    issues += exchange_notes()

    if not licenses:
        act("no licenses to remove")
    elif converted:
        try:
            client.remove_licenses(user["id"], licenses)
            act(f"removed {len(licenses)} license(s)")
        except GraphError as exc:
            msg = f"could not remove the license(s): {exc}"
            act(msg)
            issues.append(msg)
    else:
        # Pulling the license off an unconverted mailbox starts its deletion
        # clock — keep it until the conversion has actually happened.
        msg = "licenses kept — convert the mailbox first, then remove them"
        act(msg)
        issues.append(msg)
    issues += inherited_note()

    if not args.convert_shared:
        print("  manual step if mail must be retained: convert the mailbox to shared (Exchange admin center)")
    if issues:
        raise ProvisionError("offboarding finished with issues — " + "; ".join(issues))


def harden_output():
    """Make printing unable to crash a run.

    On Windows, output that is piped or redirected is encoded with the ANSI
    code page, which has no arrow, no L-with-stroke, and so on. A message
    or a display name with such a character would raise UnicodeEncodeError
    in the middle of a run — after an account was changed, before the rest
    was done. With errors="replace" the character prints as "?" instead.
    A real console is unaffected: it prints everything either way.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass   # a replaced stream without reconfigure(): leave it be


def main(argv=None):
    harden_output()
    parser = argparse.ArgumentParser(
        prog="provision",
        description="Automate Entra ID account provisioning via Microsoft Graph.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_users = subparsers.add_parser(
        "list-users", help="list all users in the tenant (auth smoke test)"
    )
    list_users.set_defaults(func=cmd_list_users)

    discover = subparsers.add_parser(
        "discover", help="look up existing accounts before deciding new vs. reuse"
    )
    discover.add_argument(
        "target", help="property number (checks each role prefix) or a UPN prefix"
    )
    discover.set_defaults(func=cmd_discover)

    new = subparsers.add_parser(
        "new", help="create a fresh account for the hire in hire.yaml"
    )
    new.add_argument("--upn", help="override the default first-initial+last-name UPN")
    new.add_argument(
        "--dry-run", action="store_true",
        help="print what would happen without changing anything",
    )
    new.add_argument(
        "--join-dls", action="store_true",
        help="also join Exchange distribution lists via Exchange Online "
             "PowerShell (prompts for your own sign-in; needs an Exchange "
             "admin or recipient management role) instead of printing them "
             "as manual steps",
    )
    new.add_argument(
        "--open-draft", action="store_true",
        help="also create the login-info email in your Outlook Drafts folder "
             "(signs in as you) with config.yaml's email_attachments and your "
             "captured signature — you review and click Send yourself",
    )
    new.set_defaults(func=cmd_new)

    reuse = subparsers.add_parser(
        "reuse", help="hand an existing role account to the hire in hire.yaml"
    )
    reuse.add_argument("--upn", help="role account to reuse (defaults to reuse_upn in hire.yaml)")
    reuse.add_argument(
        "--yes", action="store_true",
        help="actually hand the account over; without it the command only "
             "shows the account and the plan",
    )
    reuse.add_argument(
        "--force", action="store_true",
        help="proceed even when the account is enabled, or its UPN isn't a "
             "configured role account for the hire's property",
    )
    reuse.add_argument(
        "--dry-run", action="store_true",
        help="print what would happen without changing anything",
    )
    reuse.add_argument(
        "--join-dls", action="store_true",
        help="also join Exchange distribution lists via Exchange Online "
             "PowerShell (prompts for your own sign-in; needs an Exchange "
             "admin or recipient management role) instead of printing them "
             "as manual steps",
    )
    reuse.add_argument(
        "--open-draft", action="store_true",
        help="also create the login-info email in your Outlook Drafts folder "
             "(signs in as you) with config.yaml's email_attachments and your "
             "captured signature — you review and click Send yourself",
    )
    reuse.set_defaults(func=cmd_reuse)

    skus = subparsers.add_parser(
        "skus", help="list license SKUs and their IDs (for license_sku in config.yaml)"
    )
    skus.set_defaults(func=cmd_skus)

    capture = subparsers.add_parser(
        "capture-signature",
        help="save your Outlook signature (from a draft subjected "
             "'signature-capture') for --open-draft to append; signs in as you",
    )
    capture.set_defaults(func=cmd_capture_signature)

    sign_out = subparsers.add_parser(
        "sign-out",
        help="delete the cached delegated sign-in (refresh token) so "
             "--open-draft and capture-signature prompt again",
    )
    sign_out.set_defaults(func=cmd_sign_out)

    terminate = subparsers.add_parser(
        "terminate", help="offboard an account: disable, revoke sessions, strip groups and licenses"
    )
    terminate.add_argument("upn", help="the account to offboard (domain appended if omitted)")
    terminate.add_argument(
        "--yes", action="store_true",
        help="actually offboard; without it the command only previews the plan",
    )
    terminate.add_argument(
        "--convert-shared", action="store_true",
        help="also convert the mailbox to a shared mailbox before removing "
             "licenses (Exchange Online PowerShell — prompts for your own "
             "sign-in and needs an Exchange admin role)",
    )
    terminate.add_argument(
        "--dry-run", action="store_true",
        help="print what would happen without changing anything",
    )
    terminate.set_defaults(func=cmd_terminate)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except (ConfigError, GraphError, ProvisionError) as exc:
        sys.stdout.flush()  # keep any printed detail ahead of the error line
        print(f"error: {exc}", file=sys.stderr)
        audit(f"error ({args.command}): {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
