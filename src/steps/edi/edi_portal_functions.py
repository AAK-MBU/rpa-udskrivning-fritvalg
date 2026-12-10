# ruff: noqa: PLR0912, PLR0915
"""
This module contains functions to interact with the EDI portal.
These functions should be moved to mbu_dev_shared_components/solteqtand/application/edi_portal.py
"""

import ctypes
import logging
import re
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyodbc
import uiautomation as auto
from mbu_rpa_core.exceptions import BusinessError

from src.helpers import config
from src.helpers.clean_up import kill_adobe
from src.helpers.edi_redirects import build_edi_subject

logger = logging.getLogger(__name__)

# Letters the EDI portal binds as Alt shortcuts for "Næste" and "Send".
NEXT_PAGE_SHORTCUT_LETTER = "n"
SEND_MESSAGE_SHORTCUT_LETTER = "s"


def wait_for_control(
    control_type, search_params, search_depth=1, timeout=30, retry_interval=0.5
):
    """
    Waits for a given control type to become available with the specified search parameters.

    Args:
        control_type: The type of control, e.g., auto.WindowControl, auto.ButtonControl, etc.
        search_params (dict): Search parameters used to identify the control.
                            The keys must match the properties used in the control type, e.g., 'AutomationId', 'Name'.
        search_depth (int): How deep to search in the user interface.
        timeout (int): Maximum time to wait for the control, in seconds.
        retry_interval (float): Time to wait between retries, in seconds.

    Returns:
        Control: The control object if found, otherwise raises TimeoutError.

    Raises:
        TimeoutError: If the control is not found within the timeout period.
    """
    end_time = time.time() + timeout
    while time.time() < end_time:
        try:
            logger.debug(
                f"Searching for control: {search_params} at depth {search_depth}"
            )
            control = control_type(searchDepth=search_depth, **search_params)
            logger.debug(f"Control found: {control}")
            logger.debug(f"Control exists: {control.Exists(0, 0)}")
            if control.Exists(0, 0):
                logger.debug(f"Control found: {search_params}")
                return control
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f"Error while searching for control: {e}")

        time.sleep(retry_interval)
        logger.debug(f"Retrying to find control: {search_params}...")

    logger.warning(f"Timeout reached while searching for control: {search_params}")
    raise TimeoutError(
        f"Control with parameters {search_params} was not found within the {timeout} second timeout."
    )


def wait_for_control_to_disappear(
    control_type, search_params, search_depth=1, timeout=30
):
    """
    Waits for a given control type to disappear with the specified search parameters.

    Args:
        control_type: The type of control, e.g., auto.WindowControl, auto.ButtonControl, etc.
        search_params (dict): Search parameters used to identify the control.
                            The keys must match the properties used in the control type, e.g., 'AutomationId', 'Name'.
        search_depth (int): How deep to search in the user interface.
        timeout (int): How long to wait, in seconds.

    Returns:
        bool: True if the control disappeared within the timeout period, otherwise False.
    """
    end_time = time.time() + timeout
    while time.time() < end_time:
        try:
            control = control_type(searchDepth=search_depth, **search_params)
            if not control.Exists(0, 0):
                return True
        except Exception as e:  # pylint: disable=broad-except
            logger.warning(f"Error while searching for control: {e}")

        time.sleep(0.5)
        logger.debug(f"Retrying to find control: {search_params}...")

    raise TimeoutError(
        f"Control with parameters {search_params} did not disappear within the timeout period."
    )


def edi_portal_check_contractor_id(
    extern_clinic_data: dict, sleep_time: int = 5
) -> dict:
    """
    Checks if the contractor ID is valid in the EDI portal.

    Args:
        extern_clinic_data (dict): A dictionary containing the contractor ID and phone number.
        sleep_time (int): Time to wait after clicking the next button.

    Returns:
        dict: A dictionary containing the row count and whether the phone number matches.
    """
    try:
        # EDI redirects are applied by the caller (PatientContext.edi_clinic_data)
        contractor_id = extern_clinic_data[0]["contractorId"]
        clinic_phone_number = extern_clinic_data[0]["phoneNumber"]

        edi_portal_click_next_button(sleep_time=3)

        root_web_area = wait_for_control(
            auto.DocumentControl, {"AutomationId": "RootWebArea"}, search_depth=30
        )

        search_box = _find_recipient_search_box(root_web_area)

        if not search_box:
            raise RuntimeError(
                "Recipient search box not found in EDI Portal - the wizard is "
                "probably still on the patient information page."
            )

        search_box.SetFocus()
        search_box_value_pattern = search_box.GetPattern(auto.PatternId.ValuePattern)
        search_box_value_pattern.SetValue(contractor_id)
        search_box.SendKeys("{ENTER}")

        time.sleep(sleep_time)

        table_dentists = wait_for_control(
            auto.TableControl,
            {"AutomationId": "dtRecipients"},
            search_depth=50,
        )
        grid_pattern = table_dentists.GetPattern(auto.PatternId.GridPattern)
        row_count = grid_pattern.RowCount

        is_phone_number_match = False

        if grid_pattern.GetItem(1, 0).Name == "Ingen data i tabellen":
            return {"rowCount": 0, "isPhoneNumberMatch": False}

        if row_count > 0:
            for row in range(row_count):
                phone_number = grid_pattern.GetItem(row, 5).Name
                if phone_number == clinic_phone_number:
                    is_phone_number_match = True
                    break
        return {"rowCount": row_count, "isPhoneNumberMatch": is_phone_number_match}
    except Exception as e:
        logger.error(f"Error while checking contractor ID in EDI Portal: {e}")
        raise


def _focus_edge_window():
    """
    Finds the Edge window hosting the EDI portal and activates it.

    `SetActive` is used rather than `SetFocus`: it brings the window to
    the foreground and waits for the change to settle, whereas
    `SetFocus` is a bare UIA call that does not wait and returns False
    silently when it fails.

    Returns:
        The activated Edge window control.

    Raises:
        TimeoutError: If the Edge window is not found.
    """
    edge_window = wait_for_control(
        auto.WindowControl, {"ClassName": "Chrome_WidgetWin_1"}, search_depth=3
    )

    if not edge_window.SetActive():
        logger.debug("SetActive failed on the Edge window, trying SetFocus...")
        edge_window.SetFocus()

    return edge_window


def _send_alt_shortcut(letter: str) -> None:
    """
    Presses Alt+<letter> using the left Alt key.

    uiautomation's SendKeys flags every key it injects as an extended
    key. For the Alt key that means the *right* Alt, which on a Danish
    keyboard layout is AltGr - and browsers ignore accesskeys pressed
    with AltGr, since it is a character-composition modifier. Pressing
    Alt+N by hand works for exactly that reason, so the key events are
    injected here without the extended flag.

    Args:
        letter (str): The shortcut's letter, e.g. "n" for Alt+N.
    """
    vk_alt = auto.Keys.VK_MENU
    vk_letter = ord(letter.upper())

    events = (
        (vk_alt, auto.KeyboardEventFlag.KeyDown),
        (vk_letter, auto.KeyboardEventFlag.KeyDown),
        (vk_letter, auto.KeyboardEventFlag.KeyUp),
        (vk_alt, auto.KeyboardEventFlag.KeyUp),
    )

    for vk, flag in events:
        scan_code = ctypes.windll.user32.MapVirtualKeyW(vk, 0)
        auto.keybd_event(vk, scan_code, flag, 0)
        time.sleep(0.05)


def _try_send_shortcut(letter: str, wait_before: float = 2.0) -> bool:
    """
    Sends one of the EDI portal's Alt shortcuts to the page.

    The shortcuts are HTML accesskeys handled by the page, so the
    keyboard focus has to be inside the document. Nothing is done to
    move it: every step that precedes a shortcut clicks inside the page
    (the clinic checkbox, a form field), which leaves the focus exactly
    where the shortcut needs it - the same state as a person clicking
    the clinic and then hitting Alt+N.

    Args:
        letter (str): The shortcut's letter, e.g. "n" for Alt+N.
        wait_before (float): Seconds to let the page settle before
                             sending the shortcut.

    Returns:
        bool: True if the shortcut was sent, False if it could not be,
              in which case the caller falls back to clicking the button.
    """
    try:
        logger.debug(f"letting the page settle {wait_before}s before Alt+{letter}...")
        time.sleep(wait_before)

        focused = auto.GetFocusedControl()
        if focused is not None:
            logger.debug(
                f"focus is on {focused.ControlTypeName} "
                f"Name={focused.Name!r} ClassName={focused.ClassName!r}"
            )

        logger.debug(f"sending Alt+{letter}...")
        _send_alt_shortcut(letter)

        return True
    except Exception as e:  # pylint: disable=broad-except
        logger.warning(
            f"could not send Alt+{letter} ({e}), falling back to the button."
        )

        return False


def _find_recipient_search_box(root_web_area, timeout: int = 2):
    """
    Finds the recipient search box on the EDI portal's recipient page.

    Doubles as the "are we on the recipient page yet" check, since the
    box only exists there.

    Args:
        root_web_area: The portal's document control.
        timeout (int): How long to wait for each of the class variants.

    Returns:
        The search box control, or None if the page has no search box.
    """
    class_options = [
        "form-control filter_search",
        "form-control filter_search valid",
    ]

    for class_name in class_options:
        try:
            return wait_for_control(
                root_web_area.EditControl,
                {"ClassName": class_name},
                search_depth=22,
                timeout=timeout,
            )
        except TimeoutError:
            continue

    return None


def _click_next_button_control() -> None:
    """
    Locates the "Næste" button in the EDI portal and clicks it.

    Fallback for when the Alt+N shortcut cannot be sent. Looks the
    button up by name first, then by AutomationId.

    Raises:
        RuntimeError: If the button is not found on the current page.
    """
    edge_window = _focus_edge_window()

    logger.debug("edi_portal_click_next_button: searching for Næste button...")

    try:
        next_button = wait_for_control(
            edge_window.ButtonControl, {"Name": "Næste"}, search_depth=50, timeout=5
        )
    except TimeoutError:
        next_button = None

    if not next_button:
        logger.debug(
            "edi_portal_click_next_button: Næste not found by name, trying AutomationId..."
        )
        try:
            next_button = wait_for_control(
                edge_window.ButtonControl,
                {"AutomationId": "patientInformationNextButton"},
                search_depth=50,
                timeout=5,
            )
        except TimeoutError:
            next_button = None

    if not next_button:
        raise RuntimeError("Next button not found in EDI Portal")

    logger.debug("edi_portal_click_next_button: clicking button...")
    next_button.Click(simulateMove=False, waitTime=0)


def edi_portal_click_next_button(
    sleep_time: int, use_shortcut: bool = True, wait_before: float = 2.0
) -> None:
    """
    Advances the EDI portal to the next page.

    The portal exposes Alt+N as a keyboard shortcut for the "Næste"
    button, so the shortcut is sent to the page instead of locating and
    clicking the button in the UI tree. If the shortcut cannot be sent,
    the button is located and clicked instead.

    Args:
        sleep_time (int): Time to wait after advancing to the next page.
        use_shortcut (bool): Send Alt+N instead of clicking the button.
        wait_before (float): Seconds to let the current page settle
                             before sending Alt+N.
    """
    try:
        if not (
            use_shortcut and _try_send_shortcut(NEXT_PAGE_SHORTCUT_LETTER, wait_before)
        ):
            _click_next_button_control()

        logger.debug(f"edi_portal_click_next_button: sleeping {sleep_time}s...")
        time.sleep(sleep_time)
        logger.debug("edi_portal_click_next_button: done.")
    except Exception as e:
        logger.error(f"Error while clicking next button in EDI Portal: {e}")
        raise


def edi_portal_lookup_contractor_id(extern_clinic_data: dict) -> None:
    """
    Looks up the contractor ID in the EDI portal.

    Args:
        extern_clinic_data (dict): A dictionary containing the contractor ID and phone number.
    """
    try:
        # EDI redirects are applied by the caller (PatientContext.edi_clinic_data)
        contractor_id = extern_clinic_data[0]["contractorId"]

        root_web_area = wait_for_control(
            auto.DocumentControl, {"AutomationId": "RootWebArea"}, search_depth=30
        )

        search_box = _find_recipient_search_box(root_web_area)

        if not search_box:
            raise RuntimeError(
                "Recipient search box not found in EDI Portal - the wizard is "
                "probably still on the patient information page."
            )

        search_box.SetFocus()
        search_box_value_pattern = search_box.GetPattern(auto.PatternId.ValuePattern)
        search_box_value_pattern.SetValue(contractor_id)
        search_box.SendKeys("{ENTER}")
        time.sleep(5)
    except Exception as e:
        logger.error(f"Error while looking up contractor ID in EDI Portal: {e}")
        raise


def edi_portal_choose_receiver(extern_clinic_data: dict) -> None:
    """
    Chooses the receiver in the EDI portal based on a matching phone number.

    Args:
        extern_clinic_data (dict): A dictionary containing the contractor ID and phone number.
    """
    try:
        # EDI redirects are applied by the caller (PatientContext.edi_clinic_data)
        clinic_phone_number = extern_clinic_data[0]["phoneNumber"]

        table_dentists = wait_for_control(
            auto.TableControl,
            {"AutomationId": "dtRecipients"},
            search_depth=50,
        )
        grid_pattern = table_dentists.GetPattern(auto.PatternId.GridPattern)
        row_count = grid_pattern.RowCount

        logger.debug(
            f"clinic_phone_number='{clinic_phone_number}', row_count={row_count}"
        )

        if row_count > 0:
            for row in range(row_count):
                phone_number = grid_pattern.GetItem(row, 5).Name
                logger.debug(f"row={row}, col5='{phone_number}'")
                if phone_number == clinic_phone_number:
                    grid_pattern.GetItem(row, 0).Click(simulateMove=False, waitTime=0)
                    logger.debug(f"Clicked row {row}")
                    break
            else:
                logger.warning("No matching phone number found — checkbox not clicked")
    except Exception as e:
        logger.error(f"Error while choosing receiver in EDI Portal: {e}")
        raise


def edi_portal_add_content(
    edi_portal_content: dict,
    journal_continuation_text: str | None = None,
    subject_suffix: str | None = None,
) -> None:
    """
    Adds content to the EDI portal based on the provided queue element and content template.

    Args:
        edi_portal_content (dict): The content template for the EDI portal.
        journal_continuation_text (str | None): Additional text to be added to the content.
        subject_suffix (str | None): Clinic-specific subject suffix from the EDI redirect.
    """

    # Adds the clinic suffix (if any) and truncates to 66 characters
    subject = build_edi_subject(edi_portal_content["subject"], subject_suffix)

    body = edi_portal_content["body"]
    if not body:
        raise ValueError("Body is required.")

    prefix = "Besked til privat tandklinik - Frit valg: "
    note_text = ""
    if journal_continuation_text:
        if journal_continuation_text.startswith(prefix):
            note_text = journal_continuation_text[len(prefix) :]
        else:
            note_text = journal_continuation_text

    body_modified = body.replace(
        "Næste undersøgelse: @examinationDate\nRisikoprofil: @riscProfile\n@dentalPlan",
        note_text,
    )

    # Truncate body to 31150 characters to fit EDI portal limitations
    body_modified = body_modified[:31150]

    try:
        root_web_area = wait_for_control(
            auto.DocumentControl, {"AutomationId": "RootWebArea"}, search_depth=30
        )

        subject_field = wait_for_control(
            root_web_area.EditControl,
            {"AutomationId": "ContentTitleInput"},
            search_depth=50,
        )
        subject_field_value_pattern = subject_field.GetPattern(
            auto.PatternId.ValuePattern
        )
        subject_field_value_pattern.SetValue(subject)

        body_field = wait_for_control(
            root_web_area.EditControl, {"AutomationId": "ContentInput"}, search_depth=50
        )
        body_field_value_pattern = body_field.GetPattern(auto.PatternId.ValuePattern)
        body_field_value_pattern.SetValue(body_modified)

    except Exception as e:
        logger.error(f"Error while adding content in EDI Portal: {e}")
        raise


def edi_portal_upload_files(path_to_files: str) -> None:
    """
    Uploads files to the EDI portal.
    """
    upload_field = wait_for_control(
        auto.GroupControl, {"AutomationId": "createNewUpload"}, search_depth=50
    )
    upload_field.Click(simulateMove=False, waitTime=0)

    upload_dialog = wait_for_control(
        auto.WindowControl, {"Name": "Åbn"}, search_depth=5
    )

    upload_dialog_path_field = wait_for_control(
        upload_dialog.EditControl, {"ClassName": "Edit"}, search_depth=5
    )
    upload_dialog_value_pattern = upload_dialog_path_field.GetPattern(
        auto.PatternId.ValuePattern
    )
    upload_dialog_value_pattern.SetValue(path_to_files)
    upload_dialog.SendKeys("{ENTER}")

    root_web_area = wait_for_control(
        auto.DocumentControl, {"AutomationId": "RootWebArea"}, search_depth=30
    )

    element_gone = False
    timeout = 180  # Set a timeout for the upload progress check
    while not element_gone and timeout > 0:
        try:
            upload_progress = wait_for_control(
                root_web_area.TextControl,
                {
                    "Name": "En eller flere filer er under behandling. Du kan fortsætte til næste trin, når arbejdet er færdigt."
                },
                search_depth=20,
                timeout=5,
            )
            if upload_progress:
                time.sleep(5)
                timeout -= 5
                logger.debug(f"{timeout=}")
                logger.info("Waiting for upload to finish...")
            else:
                element_gone = True
                logger.info("Upload finished.")
        except TimeoutError:
            element_gone = True
            logger.warning(
                "Upload progress element not found, assuming upload finished."
            )


# The portal scans uploaded files for CPR numbers that are not the
# patient's. When it finds one it blocks the wizard with a dialog inside
# the page offering two ways out: delete the file, or tick a box saying
# the files were checked and send it anyway. The robot takes neither -
# see config.CPR_SCAN_MISMATCH_MESSAGE - so the dialog is only ever read,
# never answered.
#
# Its delete button is what the dialog is detected by: it is the one
# control that exists only while the dialog is up.
CPR_SCAN_DELETE_BUTTON_NAME = "Slet fil"
CPR_SCAN_SEARCH_DEPTH = 50
CPR_SCAN_WALK_DEPTH = 16
# How far up from the delete button the dialog box itself can sit.
CPR_SCAN_DIALOG_ANCESTORS = 4
# How many labelled children an ancestor needs before it counts as the
# dialog rather than the wrapper the delete button sits in.
CPR_SCAN_DIALOG_MIN_LABELS = 2
# The dialog does not have to name the deleted file in a field of its
# own, so its text is searched for anything shaped like a filename.
FLAGGED_FILENAME_PATTERN = re.compile(
    r"[^\s\"'<>|]+\.(?:pdf|docx?|zip|jpe?g|png|tiff?|rtf|xlsx?)",
    re.IGNORECASE,
)
# The dialog lists, per flagged file, the filename, then "Indeholder CPR",
# the offending number with its last four digits masked by the portal,
# and the page it sits on. All three are worth passing on to whoever has
# to decide whether the file should have gone out after all.
CPR_SCAN_MASKED_CPR_PATTERN = re.compile(r"^\d{6}\s*-?\s*[\dxX]{4}$")
CPR_SCAN_PAGE_PATTERN = re.compile(r"^\(\s*side\s+[^)]+\)$", re.IGNORECASE)


def _page_document(timeout: float = 2.0):
    """Return the portal's page document, or None if it is not there."""
    try:
        return wait_for_control(
            auto.DocumentControl,
            {"AutomationId": "RootWebArea"},
            search_depth=30,
            timeout=timeout,
        )
    except TimeoutError:
        return None


def _walk_page_controls(root, control_type, max_depth: int = CPR_SCAN_WALK_DEPTH):
    """Yield every control of a type under root, depth first.

    Args:
        root: Control to walk below.
        control_type: An auto.ControlType value to match, or None for
                      every control regardless of type.
        max_depth: How deep to go.

    Returns:
        list: The matching controls, in the order they were met.
    """
    found = []

    def _walk(control, depth: int) -> None:
        if depth > max_depth:
            return

        try:
            children = control.GetChildren()
        except Exception:  # pylint: disable=broad-except
            return

        for child in children:
            try:
                if control_type is None or child.ControlType == control_type:
                    found.append(child)
            except Exception:  # pylint: disable=broad-except
                continue

            _walk(child, depth + 1)

    _walk(root, 1)

    return found


def _find_page_control(control_attr, control_type, exact_name, hint, what):
    """Find a control by name, exactly first and then by a fragment.

    The exact lookup is what UIA does quickly. The fragment walk is the
    safety net for a label that differs in wording, case or spacing from
    the one hardcoded here - without it a renamed control would read as
    "no dialog", which is exactly the failure this is meant to avoid.

    Args:
        control_attr: Attribute on the document, e.g. "ButtonControl".
        control_type: The matching auto.ControlType value.
        exact_name: The expected Name.
        hint: Lower-case fragment to accept when the exact name misses.
        what: What is being looked for, for the log.

    Returns:
        The control, or None if nothing matched.
    """
    document = _page_document()
    if document is None:
        return None

    try:
        control = getattr(document, control_attr)(
            searchDepth=CPR_SCAN_SEARCH_DEPTH, Name=exact_name
        )
        if control.Exists(0, 0):
            return control
    except Exception as e:  # pylint: disable=broad-except
        logger.warning("Could not look for %s (%s).", what, e)

        return None

    candidates = _walk_page_controls(document, control_type)
    for candidate in candidates:
        try:
            name = (candidate.Name or "").strip().lower()
        except Exception:  # pylint: disable=broad-except
            continue

        if hint in name:
            logger.warning(
                "Found %s under the name %r, not the expected %r.",
                what,
                candidate.Name,
                exact_name,
            )

            return candidate

    if candidates:
        logger.info(
            "No %s on the page. Candidates were: %s",
            what,
            ", ".join(repr((c.Name or "")[:60]) for c in candidates[:15]),
        )

    return None


def _wait_for_cpr_scan_dialog(timeout: float = 5.0):
    """Wait for the CPR scan dialog's delete button to appear.

    Args:
        timeout: How long to wait before concluding no file was flagged.

    Returns:
        The delete button, or None when no dialog showed up. None is the
        normal case - most messages have nothing flagged.
    """
    deadline = time.monotonic() + timeout

    while True:
        button = _find_page_control(
            "ButtonControl",
            auto.ControlType.ButtonControl,
            CPR_SCAN_DELETE_BUTTON_NAME,
            "slet fil",
            "the CPR scan dialog's delete button",
        )
        if button is not None:
            return button

        if time.monotonic() >= deadline:
            return None

        time.sleep(0.5)


def _cpr_scan_dialog_container(button):
    """Find the dialog box the delete button sits in.

    Walks up from the button until an ancestor has labels of its own,
    which is the dialog rather than the wrapper the button sits in.

    Args:
        button: The dialog's delete button.

    Returns:
        The dialog control, or the last ancestor reached.
    """
    container = button

    for _ in range(CPR_SCAN_DIALOG_ANCESTORS):
        parent = container.GetParentControl()
        if parent is None:
            return container

        container = parent

        labelled = 0
        for child in container.GetChildren():
            name = (child.Name or "").strip()
            if name and name != CPR_SCAN_DELETE_BUTTON_NAME:
                labelled += 1

        if labelled >= CPR_SCAN_DIALOG_MIN_LABELS:
            return container

    return container


def _read_cpr_scan_dialog_texts(button, max_items: int = 40) -> list[str]:
    """Return everything the CPR scan dialog says, outermost label first.

    Best effort, and never raises: a file is about to be dropped from the
    message, so whatever the portal said about it has to reach the log
    and the notification e-mail even if the walk goes wrong.

    Args:
        button: A control inside the dialog, used to find its container.
        max_items: How many distinct labels to collect at most.

    Returns:
        list[str]: The labels found, deduplicated, in document order.
    """
    texts: list[str] = []
    seen: set[str] = set()

    try:
        container = _cpr_scan_dialog_container(button)
        if container is None:
            return texts

        for control in _walk_page_controls(container, None):
            try:
                name = (control.Name or "").strip()
            except Exception:  # pylint: disable=broad-except
                continue

            if not name or name in seen:
                continue

            seen.add(name)
            texts.append(name)

            if len(texts) >= max_items:
                break
    except Exception as e:  # pylint: disable=broad-except
        logger.info("Could not read the CPR scan dialog's text (%s).", e)

    return texts


def uploaded_filenames(path_to_files: str) -> list[str]:
    """Pull the bare filenames out of the upload step's path string.

    The upload field is fed one string of quoted, space-separated paths,
    which is also the only record of what went up.

    Args:
        path_to_files: The string handed to edi_portal_upload_files.

    Returns:
        list[str]: The filenames, without their directories.
    """
    paths = re.findall(r'"([^"]+)"', path_to_files or "")
    if not paths:
        paths = (path_to_files or "").split()

    return [path.replace("/", "\\").rsplit("\\", 1)[-1] for path in paths if path]


def _identify_flagged_files(texts: list[str], known_filenames: list[str]) -> list[dict]:
    """Work out which file the dialog is complaining about, and why.

    The dialog puts each flagged file on a label of its own, followed by
    the CPR number it found and the page that number is on, so the list
    is read in order and a filename opens a new record. Matching against
    the files the robot itself uploaded is exact and needs no guessing at
    the portal's wording; the filename pattern catches a file the portal
    named some other way, e.g. after renaming it.

    Args:
        texts: What the dialog says, from _read_cpr_scan_dialog_texts.
        known_filenames: The files this message uploaded.

    Returns:
        list[dict]: One entry per flagged file, each holding "name",
                    "identified" (whether the name came from the upload
                    list rather than a guess), "foreign_cpr" and "page",
                    the last two None when the dialog did not say.
                    Empty when the dialog named no file at all.
    """
    known = {name.lower(): name for name in known_filenames if name}
    files: list[dict] = []
    current: dict | None = None

    for text in texts:
        stripped = text.strip()
        match = known.get(stripped.lower())

        if match or FLAGGED_FILENAME_PATTERN.fullmatch(stripped):
            current = {
                "name": match or stripped,
                "identified": bool(match),
                "foreign_cpr": None,
                "page": None,
            }
            files.append(current)
            continue

        # Anything before the first filename belongs to the dialog's own
        # header, which names the patient and so their CPR number too.
        if current is None:
            continue

        if current["foreign_cpr"] is None and CPR_SCAN_MASKED_CPR_PATTERN.match(
            stripped
        ):
            current["foreign_cpr"] = stripped
        elif CPR_SCAN_PAGE_PATTERN.match(stripped):
            current["page"] = stripped.strip("()").strip()

    if files:
        return files

    # Nothing stood on a label of its own: fall back to searching the
    # dialog's text as one blob, which gives a name but no detail.
    blob = " | ".join(texts).lower()

    for name in known_filenames:
        if name and name.lower() in blob:
            files.append(
                {"name": name, "identified": True, "foreign_cpr": None, "page": None}
            )

    if files:
        return files

    for match in FLAGGED_FILENAME_PATTERN.finditer(blob):
        name = match.group(0)
        if any(entry["name"] == name for entry in files):
            continue

        files.append(
            {"name": name, "identified": False, "foreign_cpr": None, "page": None}
        )

    return files


def _describe_flagged_file(entry: dict) -> str:
    """Describe one flagged file for the message a human will read.

    Args:
        entry: One file from _identify_flagged_files.

    Returns:
        str: A Danish phrase naming the file and what was found in it.
    """
    text = entry.get("name") or "et dokument, som portalen ikke navngav"

    detail = []
    if entry.get("foreign_cpr"):
        detail.append(f"indeholder CPR-nummer {entry['foreign_cpr']}")
    if entry.get("page"):
        detail.append(entry["page"])

    if detail:
        text += " (" + ", ".join(detail) + ")"

    return text


def edi_portal_handle_cpr_scan_popup(
    path_to_files: str = "",
    timeout: float = 5.0,
) -> None:
    """Stop the run if the portal's CPR scan flagged an uploaded file.

    Called after the Naeste that follows the upload, because the dialog
    only appears once that Naeste is pressed. With nothing flagged this
    does nothing and the wizard is already a page further on.

    The dialog offers to delete the file or to send it anyway. The robot
    takes neither. Deleting would send a journalforsendelse quietly
    missing a document, and confirming would send another person's CPR
    number to a private clinic; both are decisions for a human. So this
    raises, nothing is sent, and the item goes to pending user with the
    file named and the way out spelled out. Removing the offending
    document in Solteq lets the next run through.

    Args:
        path_to_files: The upload step's path string, used to name the
                       flagged file. Without it the dialog's own text is
                       all there is to go on.
        timeout: How long to wait for a dialog after Naeste.

    Raises:
        BusinessError: If the portal flagged any uploaded file.
    """
    button = _wait_for_cpr_scan_dialog(timeout=timeout)
    if button is None:
        logger.info("No CPR scan dialog appeared after Naeste.")

        return

    texts = _read_cpr_scan_dialog_texts(button)
    if texts:
        logger.warning("CPR scan dialog says: %s", " | ".join(texts))

    files = _identify_flagged_files(texts, uploaded_filenames(path_to_files))
    described = [_describe_flagged_file(entry) for entry in files]

    logger.error(
        "CPR scan flagged %s. Nothing will be sent for this patient.",
        "; ".join(described) if described else "a file the dialog did not name",
    )

    message = config.CPR_SCAN_MISMATCH_MESSAGE
    if described:
        message += " Dokument: " + "; ".join(described) + "."
    elif texts:
        message += " EDI-portalen skrev: " + " | ".join(texts) + "."

    raise BusinessError(f"{message} {config.CPR_SCAN_MISMATCH_CODE}")


def edi_portal_choose_priority(priority: str = "Rutine") -> None:
    """
    Chooses the priority in the EDI portal.

    Args:
        priority (str): The priority to be set.
    """
    try:
        priority_field = wait_for_control(
            auto.RadioButtonControl,
            {"Name": f"{priority}"},
            search_depth=21,
        )
        priority_field.Click(simulateMove=False, waitTime=0)
    except Exception as e:
        logger.error(f"Error while choosing priority in EDI Portal: {e}")
        raise


def _click_send_message_button_control() -> None:
    """
    Locates the "Send" button in the EDI portal and clicks it.

    Fallback for when the Alt+S shortcut cannot be sent.

    Raises:
        TimeoutError: If the button is not found.
    """
    root_web_area = wait_for_control(
        auto.DocumentControl, {"AutomationId": "RootWebArea"}, search_depth=30
    )

    send_message_button = wait_for_control(
        root_web_area.ButtonControl,
        {"AutomationId": "submitButton"},
        search_depth=4,
    )
    send_message_button.Click(simulateMove=False, waitTime=0)


def edi_portal_send_message(
    use_shortcut: bool = True, wait_before: float = 2.0
) -> None:
    """
    Sends a message in the EDI portal.

    The portal exposes Alt+S as a keyboard shortcut for the "Send"
    button, so the shortcut is sent to the Edge window instead of
    locating and clicking the button in the UI tree. If the shortcut
    cannot be sent, the button is located and clicked instead.

    Args:
        use_shortcut (bool): Send Alt+S instead of clicking the button.
        wait_before (float): Seconds to let the page settle before
                             sending Alt+S.
    """
    try:
        if not (
            use_shortcut
            and _try_send_shortcut(SEND_MESSAGE_SHORTCUT_LETTER, wait_before)
        ):
            _click_send_message_button_control()

        logger.info("Message sent successfully.")
    except Exception as e:
        logger.error(f"Error while sending message in EDI Portal: {e}")
        raise


def _find_latest_matching_row(grid_pattern, subject: str) -> int | None:
    """Find the most recent row in the sent grid matching the given subject."""

    def _parse_date(date_str: str) -> datetime | None:
        """Parse date from format like '11-09-2025 13:28' or '22-10-2026 09.25'.

        The portal renders the time with either a colon or a dot
        depending on the machine's regional settings, so both are
        accepted - an unparsed date makes the row count as no match.
        """
        if not date_str:
            return None
        try:
            date, time = date_str.split(" ")
            day, month, year = date.split("-")
            hour, minute = time.replace(".", ":").split(":")
            return datetime(
                int(year), int(month), int(day), int(hour), int(minute), tzinfo=UTC
            )
        except ValueError:
            return None

    row_count = grid_pattern.RowCount
    latest_matching_row = None
    latest_date = None

    for row in range(1, row_count):
        message = grid_pattern.GetItem(row, 6).Name or ""
        date_str = grid_pattern.GetItem(row, 2).Name or ""

        if subject not in message:
            continue

        parsed_date = _parse_date(date_str)
        if parsed_date is not None and (
            latest_date is None or parsed_date > latest_date
        ):
            latest_matching_row = row
            latest_date = parsed_date

    return latest_matching_row


def _get_receipt_download_menu(root_web_area) -> object:
    """Click into the dropdown menu for downloading a receipt, trying both CSS class variants."""
    menu_popup = None

    with suppress(TimeoutError):
        menu_popup = wait_for_control(
            root_web_area.ListControl,
            {"ClassName": "dropdown-menu show"},
            search_depth=50,
            timeout=15,
        )

    if not menu_popup:
        with suppress(TimeoutError):
            menu_popup = wait_for_control(
                root_web_area.ListControl,
                {"ClassName": "dropdown-menu"},
                search_depth=50,
                timeout=15,
            )

    if not menu_popup:
        raise TimeoutError("Could not find dropdown menu with any method")

    return wait_for_control(
        root_web_area.ListControl,
        {"ClassName": "dropdown-menu show"},
        search_depth=50,
    )


def _wait_for_receipt_download(timeout: int = 60) -> Path:
    """Poll the Downloads folder until a Meddelelse*.pdf appears."""

    time.sleep(5)
    kill_adobe()
    download_path = Path.home() / "Downloads"
    start_time = time.time()

    while time.time() - start_time < timeout:
        receipt = next(download_path.glob("Meddelelse*.pdf"), None)
        if receipt is not None:
            logger.info(f"Receipt downloaded: {receipt}")
            return receipt
        logger.info("Waiting for receipt to download...")
        time.sleep(1)

    raise FileNotFoundError(
        "No file starting with 'Meddelelse' and ending with '.pdf' was found within the timeout period."
    )


def edi_portal_get_journal_sent_receip(subject: str) -> str:
    """
    Checks if the message was sent successfully in the EDI portal,
    and downloads the receipt.

    Args:
        subject (str): The subject of the message to check.

    Raises:
        RuntimeError: If the message was not sent successfully.
    """
    try:
        root_web_area = wait_for_control(
            auto.DocumentControl, {"AutomationId": "RootWebArea"}, search_depth=30
        )
        table_post_messages = wait_for_control(
            auto.TableControl, {"AutomationId": "dtSent"}, search_depth=50
        )
        grid_pattern = table_post_messages.GetPattern(auto.PatternId.GridPattern)

        latest_matching_row = _find_latest_matching_row(grid_pattern, subject)

        if latest_matching_row is None:
            logger.warning("Message not sent.")
            raise RuntimeError("Message not sent.")

        logger.info(f"Using latest matching row {latest_matching_row}")

        # Get the row's Y coordinate from the grid cell (any column works for Y)
        row_cell = grid_pattern.GetItem(latest_matching_row, 0)
        table_rect = table_post_messages.BoundingRectangle
        row_rect = row_cell.BoundingRectangle
        row_y = (row_rect.top + row_rect.bottom) // 2

        # Step 1: hover over the row center to ensure the ... button is rendered
        row_center_x = (table_rect.left + table_rect.right) // 2
        logger.debug(
            f"hovering row center at ({row_center_x}, {row_y}) to trigger ... button"
        )
        auto.MoveTo(row_center_x, row_y, moveSpeed=0.5, waitTime=0)
        time.sleep(0.5)

        # Step 2: find the ... button via proper tree traversal (not column index)
        def _find_first_button(ctrl, max_depth=10):
            if max_depth <= 0:
                return None
            for child in ctrl.GetChildren():
                if child.ControlType == auto.ControlType.ButtonControl:
                    return child
                found = _find_first_button(child, max_depth - 1)
                if found:
                    return found
            return None

        table_children = table_post_messages.GetChildren()
        logger.debug(f"table has {len(table_children)} children")
        # children[0] = header row, data rows start at [1]
        target_row_ctrl = (
            table_children[latest_matching_row]
            if latest_matching_row < len(table_children)
            else None
        )
        logger.debug(f"target_row_ctrl={target_row_ctrl}")

        dots_button = _find_first_button(target_row_ctrl) if target_row_ctrl else None
        logger.debug(f"dots_button via tree={dots_button}")

        if dots_button:
            dots_pos = dots_button.GetClickablePoint()
            logger.debug(f"moving to ... button at {dots_pos}")
            auto.MoveTo(dots_pos[0], dots_pos[1], moveSpeed=0.5, waitTime=0)
        else:
            # Fallback: midpoint between cell right and table right
            fallback_x = (row_rect.right + table_rect.right) // 2
            dots_pos = (fallback_x, row_y)
            logger.debug(
                f"button not found in tree, fallback hover at ({fallback_x}, {row_y})"
            )
            auto.MoveTo(fallback_x, row_y, moveSpeed=0.5, waitTime=0)
        time.sleep(0.5)

        # The "Gem" HyperlinkControl is only in the UIA tree when the mouse physically
        # hovers over it. The action dropdown doesn't appear as a ListControl while
        # hovering the ... button — items only materialise when hovered directly.
        # Strategy: scan downward from dots_pos in small steps. CSS hover keeps the
        # dropdown open as the mouse moves through it, so we stop as soon as we find
        # the "Gem" hyperlink in the tree.
        def _find_gem_hyperlink(ctrl, depth=0, max_depth=15):
            if depth > max_depth:
                return None
            try:
                if (
                    ctrl.ControlType == auto.ControlType.HyperlinkControl
                    and (ctrl.Name or "").strip() == "Gem"
                ):
                    logger.debug(f"found Gem hyperlink: rect={ctrl.BoundingRectangle}")
                    return ctrl
            except Exception:
                pass
            for child in ctrl.GetChildren():
                result = _find_gem_hyperlink(child, depth + 1, max_depth)
                if result:
                    return result
            return None

        # The dropdown opens to the LEFT of the ... button.
        # Phase 1: scan left from dots_pos until we detect we're inside the dropdown
        # (any nearby hyperlink becomes visible in the UIA tree).
        # Phase 2: from that x position, scan downward to find "Gem".
        def _find_any_nearby_hyperlink(ctrl, dots_x, dots_y, depth=0, max_depth=15):
            """Return any HyperlinkControl that is spatially within the dropdown area."""
            if depth > max_depth:
                return None
            try:
                if ctrl.ControlType == auto.ControlType.HyperlinkControl:
                    rect = ctrl.BoundingRectangle
                    if (
                        dots_x - 500 < rect.left < dots_x
                        and dots_y - 50 < rect.top < dots_y + 500
                        and rect.width > 0
                        and rect.height > 0
                    ):
                        return ctrl
            except Exception:
                pass
            for child in ctrl.GetChildren():
                result = _find_any_nearby_hyperlink(
                    child, dots_x, dots_y, depth + 1, max_depth
                )
                if result:
                    return result
            return None

        gem_link = None

        # APPROACH 1: check the ... button's parent/ancestor tree for a ListControl sibling.
        # Accessibility Insights showed the dropdown as: group > [button "", list ""].
        # We walk up a few ancestor levels and print every child for debug.
        logger.debug(
            "Approach 1: inspecting button ancestor tree for ListControl sibling"
        )
        gem_item_rect = None
        gem_list_item = None
        ancestor = dots_button.GetParentControl()
        for level in range(4):
            if ancestor is None:
                logger.debug(f"  level {level}: ancestor is None, stopping")
                break
            try:
                children = ancestor.GetChildren()
            except Exception as exc:
                logger.debug(f"  level {level}: GetChildren failed: {exc}")
                break
            logger.debug(
                f"  level {level}: ancestor type={ancestor.ControlType}, "
                f"rect={ancestor.BoundingRectangle}, children={len(children)}"
            )
            for child in children:
                logger.debug(
                    f"    child type={child.ControlType}, "
                    f"name={repr(child.Name)}, rect={child.BoundingRectangle}"
                )
                if child.ControlType == auto.ControlType.ListControl:
                    logger.debug(f"    ^ ListControl found at level {level}")
                    for item in child.GetChildren():
                        item_name = (item.Name or "").strip()
                        logger.debug(
                            f"      list item: {repr(item_name)}, rect={item.BoundingRectangle}"
                        )
                        if "Gem" in item_name and "PDF" not in item_name:
                            gem_item_rect = item.BoundingRectangle
                            gem_list_item = item
                            logger.debug("      ^ matched 'Gem' item")
                    break
            if gem_item_rect:
                break
            ancestor = ancestor.GetParentControl()

        def _find_control_by_name(ctrl, name, depth=0, max_depth=20):
            """Find any UIA control whose Name matches, regardless of ControlType."""
            if depth > max_depth:
                return None
            try:
                if (ctrl.Name or "").strip() == name:
                    logger.debug(
                        f"  found {repr(name)}: type={ctrl.ControlType}, "
                        f"rect={ctrl.BoundingRectangle}"
                    )
                    return ctrl
            except Exception:
                pass
            for child in ctrl.GetChildren():
                result = _find_control_by_name(child, name, depth + 1, max_depth)
                if result:
                    return result
            return None

        def _click_gem_som_pdf(label):
            """Search tree for 'Gem som PDF' and click it. Returns True on success."""
            ctrl = _find_control_by_name(root_web_area, "Gem som PDF")
            if ctrl:
                logger.debug(
                    f"{label}: clicking 'Gem som PDF' rect={ctrl.BoundingRectangle}"
                )
                ctrl.Click(simulateMove=False, waitTime=0)
                return True
            logger.debug(f"{label}: 'Gem som PDF' not in tree")
            return False

        # APPROACH 1: sibling ListControl found — use the saved gem_list_item reference
        # directly instead of scanning for a 'Gem' HyperlinkControl (which never appears
        # in the tree; the ListItemControl IS the accessible element).
        if gem_item_rect and gem_list_item is not None:
            # 1a — hover the left text area of the item and wait for a possible submenu
            text_x = gem_item_rect.left + 20
            text_y = (gem_item_rect.top + gem_item_rect.bottom) // 2
            logger.debug(f"Approach 1a: moving to Gem text area ({text_x}, {text_y})")
            auto.MoveTo(text_x, text_y, moveSpeed=0.3, waitTime=0)
            time.sleep(1.0)
            if _click_gem_som_pdf("Approach 1a — hover"):
                return _wait_for_receipt_download()

            # 1b — maybe a 'Gem' hyperlink appeared after hover (historical behaviour)
            gem_link_now = _find_gem_hyperlink(root_web_area)
            if gem_link_now:
                pos = gem_link_now.GetClickablePoint()
                logger.debug(f"Approach 1b: 'Gem' hyperlink appeared, moving to {pos}")
                auto.MoveTo(pos[0], pos[1], moveSpeed=0.3, waitTime=0)
                time.sleep(0.5)
                if _click_gem_som_pdf("Approach 1b — after Gem hyperlink hover"):
                    return _wait_for_receipt_download()

            # 1c — invoke the Gem ListItemControl via UIA (no physical mouse movement)
            logger.debug("Approach 1c: InvokePattern on Gem ListItemControl")
            try:
                gem_list_item.GetInvokePattern().Invoke()
                time.sleep(0.5)
                if _click_gem_som_pdf("Approach 1c — after InvokePattern"):
                    return _wait_for_receipt_download()
            except Exception as exc:
                logger.debug(f"Approach 1c: InvokePattern raised {exc}")

            # 1d — UIA Click on the Gem ListItemControl (no physical mouse movement)
            logger.debug(
                "Approach 1d: Click(simulateMove=False) on Gem ListItemControl"
            )
            try:
                gem_list_item.Click(simulateMove=False, waitTime=0)
                time.sleep(0.5)
                if _click_gem_som_pdf("Approach 1d — after ListItem click"):
                    return _wait_for_receipt_download()
            except Exception as exc:
                logger.debug(f"Approach 1d: Click raised {exc}")

            logger.debug(
                "Approach 1: all sub-approaches exhausted, falling through to Approach 2"
            )

        # APPROACH 2: 2D scan — try positions to the left of and around the ... button.
        # Items only appear as hyperlinks in the UIA tree when the mouse physically
        # hovers over the element text.
        gem_link = None
        logger.debug(f"Approach 2: starting 2D scan. dots_pos={dots_pos}")
        y_offsets = []
        for step in range(0, 250, 20):
            y_offsets.append(step)
            if step != 0:
                y_offsets.append(-step)

        for x_offset in range(50, 450, 50):
            scan_x = dots_pos[0] - x_offset
            for y_off in y_offsets:
                scan_y = dots_pos[1] + y_off
                auto.MoveTo(scan_x, scan_y, moveSpeed=0, waitTime=0)
                time.sleep(0.1)
                gem_link = _find_gem_hyperlink(root_web_area)
                if gem_link:
                    logger.debug(
                        f"Approach 2: 'Gem' hyperlink at ({scan_x}, {scan_y}) "
                        f"x_offset={x_offset}, y_offset={y_off}"
                    )
                    break
                logger.debug(f"Approach 2: ({scan_x}, {scan_y}) — no match yet")
            if gem_link:
                break

        if gem_link is not None:
            pos = gem_link.GetClickablePoint()
            logger.debug(f"Approach 2: Gem hyperlink clickable point: {pos}")
            auto.MoveTo(pos[0], pos[1], moveSpeed=0.3, waitTime=0)
            time.sleep(0.5)
            if _click_gem_som_pdf("Approach 2 — after Gem hyperlink hover"):
                return _wait_for_receipt_download()

        # Final fallback: the dropdown may still be visible from a prior hover
        if _click_gem_som_pdf("Approach 2 — direct search after full scan"):
            return _wait_for_receipt_download()

        raise RuntimeError(
            "Could not find 'Gem som PDF' — run with DEBUG logging to see the "
            "dropdown structure"
        )

    except Exception as e:
        logger.error(f"Error while downloading the receipt from EDI Portal: {e}")
        raise


def rename_file(file_path: str, new_name: str, extension: str) -> str:
    """
    Renames a file and returns its new path.

    Args:
        file_path (str): Full path to the file to rename.
        new_name   (str): New filename without extension.
        extension  (str): New extension (e.g. '.pdf').

    Returns:
        str: Absolute path to the renamed file.

    Raises:
        FileNotFoundError: If the source file does not exist.
        OSError:           If the rename operation fails.
    """
    path = Path(file_path)

    if not path.exists():
        raise FileNotFoundError(f"File not found: {file_path}")

    new_file_path = path.parent / f"{new_name}{extension}"
    path.rename(new_file_path)
    return str(new_file_path)


def get_constants(conn_string: str, name: str) -> list:
    """Retrieve the constants from the database."""
    try:
        query = """
            SELECT
                *
            FROM
                [RPA].[rpa].[Constants]
            WHERE
                [name] = ?
        """
        params = (name,)

        with pyodbc.connect(conn_string) as conn, conn.cursor() as cursor:
            cursor.execute(query, params)
            columns = [column[0] for column in cursor.description]
            constant_value = [
                dict(zip(columns, row, strict=True)) for row in cursor.fetchall()
            ]
        return constant_value
    except pyodbc.Error as e:
        logger.error(f"Database error: {e}")
        raise
    except Exception as e:
        logger.error(f"Error retrieving constants: {e}")
        raise


def edi_portal_is_patient_data_sent(subject: str) -> bool:
    """
    Checks if the patient data has been sent in the EDI portal.

    Returns:
        bool: True if the patient data has been sent, False otherwise.
    """

    def _parse_date(date_str: str) -> datetime | None:
        """Parse date from format like '11-09-2025 13:28' or '22-10-2026 09.25'.

        The portal renders the time with either a colon or a dot
        depending on the machine's regional settings, so both are
        accepted - an unparsed date makes the row count as no match.
        """
        if not date_str:
            return None
        try:
            date, time = date_str.split(" ")
            day, month, year = date.split("-")
            hour, minute = time.replace(".", ":").split(":")
            return datetime(
                int(year), int(month), int(day), int(hour), int(minute), tzinfo=UTC
            )
        except ValueError:
            return None

    logger.debug(
        f"edi_portal_is_patient_data_sent: checking if already sent for subject='{subject}'"
    )
    try:
        url_field = wait_for_control(
            auto.EditControl,
            {"Name": "Adresse- og søgelinje"},
            search_depth=25,
            # auto.EditControl, {"Name": "Address and search bar"}, search_depth=25
        )
        url_field_value_pattern = url_field.GetPattern(auto.PatternId.ValuePattern)
        url_field_value_pattern.SetValue("https://ediportalen.dk/Messages/Sent")
        url_field.SendKeys("{ENTER}")
        logger.debug(
            "edi_portal_is_patient_data_sent: navigating to Sent page, sleeping 5s..."
        )
        time.sleep(5)

        test = wait_for_control(
            auto.WindowControl, {"ClassName": "Chrome_WidgetWin_1"}, search_depth=3
        )

        test.SetFocus()
        next_test = wait_for_control(
            test.PaneControl, {"ClassName": "BrowserRootView"}, search_depth=4
        )

        table_post_messages = wait_for_control(
            next_test.TableControl, {"AutomationId": "dtSent"}, search_depth=50
        )
        grid_pattern = table_post_messages.GetPattern(auto.PatternId.GridPattern)
        row_count = grid_pattern.RowCount
        success_message = False

        # if row_count > 0:
        #     for row in range(1, row_count):
        #         message = grid_pattern.GetItem(row, 5).Name
        #         print(f"{subject=}, {message=}")
        #         if subject == message:
        #             success_message = True
        #             break

        # Define one month ago here
        one_month_ago = datetime.now(UTC) - timedelta(days=30)

        if row_count > 0:
            for row in range(1, row_count):
                message = grid_pattern.GetItem(row, 6).Name or ""
                date_str = grid_pattern.GetItem(row, 2).Name or ""

                logger.debug(f"Row {row}: message='{message}', date='{date_str}'")

                # Check if message contains the target text
                if subject not in message:
                    continue

                # Parse the date and check the message is recent enough
                parsed_date = _parse_date(date_str)
                if parsed_date is None:
                    logger.warning(f"Could not parse date: {date_str}")
                    continue

                # Both must hold: the message carries the subject, and it
                # was sent within the last month
                if parsed_date > one_month_ago:
                    success_message = True
                    logger.info(
                        f"Found matching row {row}: message contains '{subject}' and was sent {parsed_date}, within the last month"
                    )
                    break

                logger.debug(
                    f"Message contains '{subject}' but was sent {parsed_date}, more than a month ago"
                )

        logger.debug(
            f"edi_portal_is_patient_data_sent: success_message={success_message}"
        )
        if success_message:
            logger.debug(
                "edi_portal_is_patient_data_sent: already sent → returning True"
            )
            return True

        logger.debug("edi_portal_is_patient_data_sent: not sent → returning False")
        return False
    except TimeoutError:
        logger.debug("edi_portal_is_patient_data_sent: TimeoutError → returning False")
        return False
    except Exception as e:
        logger.error(f"Error while checking if patient data is sent in EDI Portal: {e}")
        raise


def edi_portal_go_to_sent_messages(
    wait_before: float = 3.0, sleep_time: int = 5
) -> None:
    """
    Navigates to the EDI portal's list of sent messages.

    Sending a message leaves the portal on the inbox, but the receipt is
    read from the sent list, so we navigate there explicitly instead of
    relying on where the portal happens to land after a send.

    Args:
        wait_before (float): Seconds to wait after the send before
                             navigating, so the send completes first.
        sleep_time (int): Seconds to wait for the sent list to load.
    """
    try:
        logger.debug(f"go_to_sent_messages: waiting {wait_before}s after the send...")
        time.sleep(wait_before)

        url_field = wait_for_control(
            auto.EditControl,
            {"Name": "Adresse- og søgelinje"},
            search_depth=25,
            # auto.EditControl, {"Name": "Address and search bar"}, search_depth=25
        )
        url_field_value_pattern = url_field.GetPattern(auto.PatternId.ValuePattern)
        url_field_value_pattern.SetValue("https://ediportalen.dk/Messages/Sent")
        url_field.SendKeys("{ENTER}")

        logger.debug(f"go_to_sent_messages: navigating, sleeping {sleep_time}s...")
        time.sleep(sleep_time)
        logger.debug("go_to_sent_messages: done.")
    except Exception as e:
        logger.error(f"Error while navigating to the sent messages in EDI Portal: {e}")
        raise


def edi_portal_go_to_send_journal() -> None:
    """
    Navigates to the 'Opret ny journalforsendelse' section in the EDI portal.
    """
    try:
        url_field = wait_for_control(
            auto.EditControl,
            {"Name": "Adresse- og søgelinje"},
            search_depth=25,
            # auto.EditControl, {"Name": "Address and search bar"}, search_depth=25
        )
        url_field_value_pattern = url_field.GetPattern(auto.PatternId.ValuePattern)
        url_field_value_pattern.SetValue("https://ediportalen.dk/Journal/Create")
        url_field.SendKeys("{ENTER}")
        logger.debug("edi_portal_go_to_send_journal: navigating, sleeping 5s...")
        time.sleep(5)
        logger.debug("edi_portal_go_to_send_journal: done.")
    except Exception as e:
        logger.error(f"Error while navigating to 'Send journal' in EDI Portal: {e}")
        raise
