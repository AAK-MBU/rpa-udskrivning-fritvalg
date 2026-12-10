"""This module provides the EDI portal handler for processing EDI-related tasks."""

import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pyodbc
from mbu_rpa_core.exceptions import BusinessError

from src.helpers.edi_redirects import build_edi_subject
from src.steps.edi import edi_portal_functions as edifuncs

logger = logging.getLogger(__name__)


# Context object to hold all inputs and intermediate state
@dataclass
class EdiContext:
    """
    EdiContext is a context object that holds all inputs and intermediate state
    required for processing in the EDI portal handler.

    Attributes:
        extern_clinic_data (Dict[str, Any]): External clinic data as the EDI portal
            should see it (EDI redirect already applied, see PatientContext.edi_clinic_data).
        subject_suffix (str | None): Clinic-specific suffix for the subject, from the EDI redirect.
        queue_element (Dict[str, Any]): Queue element containing relevant information.
        journal_note (str): Note to be added to the journal.
        path_to_files_for_upload (str): Path to the files that need to be uploaded.
        subject (str): Subject of the context. Defaults to an empty string.
        receipt_path (Optional[str]): Path to the receipt file. Defaults to None.
        consent (bool): Whether the patient has given consent to upload files.
    """

    extern_clinic_data: dict[str, Any]
    queue_element: dict[str, Any]
    path_to_files_for_upload: str
    consent: bool
    subject_suffix: str | None = None
    subject: str | None = None
    journal_note: str | None = None
    value_data: dict[str, Any] | None = None
    receipt_path: str | None = None


# A pipeline step is any callable that receives the context and operates on it
Step = Callable[[EdiContext], bool | None]


def _handle_cpr_scan(context: EdiContext) -> None:
    """Stop the run if the portal's CPR scan flagged an uploaded file.

    The pipeline reads a truthy step return as "this patient is already
    done, skip ahead to the last three steps", so this returns nothing
    whatever the scan handler does. It either returns None or raises.

    Args:
        context: The pipeline context, read for the uploaded paths.
    """
    if not context.consent:
        # Without consent nothing was uploaded, so nothing can be flagged.
        return

    edifuncs.edi_portal_handle_cpr_scan_popup(
        path_to_files=context.path_to_files_for_upload
    )


def edi_portal_handler(context: EdiContext) -> str | None:
    """
    Executes the end-to-end EDI portal workflow using a Context object.

    Steps are defined as functions (or lambdas) that take the shared context,
    enabling cleaner signatures and centralized state management.

    Args:
        context (EdiContext):
            Holds all input parameters and manages intermediate state such as
            computed subject lines and receipt paths.

    Returns:
        Optional[str]:
            Path to the renamed PDF receipt, or None on failure.
    """

    def get_constant(constant_name: str, conn_string: str) -> dict[str, Any] | None:
        """
        Fetch a single constant from the [RPA].[rpa].[Constants] table.

        Args:
            constant_name: Constant's [name] column value to match.
            conn_string:   ODBC connection string.

        Returns:
            A dict with ``{"name": ..., "value": ...}`` if the row exists,
            otherwise **None**.

        Raises:
            pyodbc.Error: Propagates any database errors.
        """
        query = """
            SELECT [name], [value]
            FROM   [RPA].[rpa].[Constants]
            WHERE  [name] = ?
        """

        with pyodbc.connect(conn_string) as conn:
            row = conn.cursor().execute(query, constant_name).fetchone()

        if row is None:
            return None

        return {"name": row.name, "value": row.value}

    conn_string = os.getenv("DBCONNECTIONSTRINGPROD", "")
    constant = get_constant(
        constant_name="udskrivning_edi_portal_content",
        conn_string=conn_string,
    )
    if constant is None:
        raise RuntimeError(
            "Constant 'udskrivning_edi_portal_content' not found in the database."
        )

    # Data til edi_portal_content
    context.value_data = (
        json.loads(constant["value"])
        if isinstance(constant["value"], str)
        else constant["value"]
    )

    patient_name = context.queue_element.get("patient_name")
    subject = context.value_data["edi_portal_content"]["subject"]

    base_subject = subject

    # Adds the clinic suffix (if any) and truncates to 66 characters
    subject = build_edi_subject(base_subject, context.subject_suffix)

    context.subject = subject

    # Define the ordered list of pipeline steps
    pipeline: list[Step] = [
        # Navigation
        lambda _: edifuncs.edi_portal_is_patient_data_sent(subject=base_subject),
        lambda _: edifuncs.edi_portal_go_to_send_journal(),
        # The patient page is reached by a browser navigation and will not
        # reliably take keyboard focus, so this one transition is clicked.
        lambda _: edifuncs.edi_portal_click_next_button(
            sleep_time=2, use_shortcut=False
        ),
        # Contractor lookup and selection
        lambda ctxt: edifuncs.edi_portal_lookup_contractor_id(
            extern_clinic_data=ctxt.extern_clinic_data
        ),
        lambda ctxt: edifuncs.edi_portal_choose_receiver(
            extern_clinic_data=ctxt.extern_clinic_data
        ),
        lambda _: edifuncs.edi_portal_click_next_button(sleep_time=2),
        # Add journal content
        lambda ctxt: edifuncs.edi_portal_add_content(
            edi_portal_content=ctxt.value_data["edi_portal_content"],
            journal_continuation_text=ctxt.journal_note,
            subject_suffix=ctxt.subject_suffix,
        ),
        lambda _: edifuncs.edi_portal_click_next_button(sleep_time=2),
        # File upload
        lambda ctxt: (
            edifuncs.edi_portal_upload_files(
                path_to_files=ctxt.path_to_files_for_upload
            )
            if ctxt.consent
            else None
        ),
        lambda _: edifuncs.edi_portal_click_next_button(sleep_time=2),
        # The CPR scan warning only appears once Naeste has been pressed,
        # and it blocks the wizard until the flagged file is dealt with.
        # The robot deals with it by stopping: this raises a BusinessError
        # and nothing below runs. Does nothing when no file was flagged.
        _handle_cpr_scan,
        # Priority & send
        # lambda ctxt: edifuncs.edi_portal_choose_priority(),
        lambda _: edifuncs.edi_portal_click_next_button(sleep_time=10),
        lambda _: time.sleep(5),
        lambda _: edifuncs.edi_portal_send_message(),
        # Sending leaves the portal on the inbox, so go to the sent list
        # the receipt is read from. Runs in the already-sent case too.
        lambda _: edifuncs.edi_portal_go_to_sent_messages(),
        # Retrieve the sent receipt
        lambda ctxt: setattr(
            ctxt,
            "receipt_path",
            edifuncs.edi_portal_get_journal_sent_receip(subject=base_subject),
        ),
        # Rename the receipt on disk
        lambda ctxt: setattr(
            ctxt,
            "receipt_path",
            edifuncs.rename_file(
                file_path=ctxt.receipt_path,  # type: ignore
                new_name=f"EDI Portal - {patient_name}",
                extension=".pdf",
            ),
        ),
    ]

    step_names = [
        "is_patient_data_sent",
        "go_to_send_journal",
        "click_next (page 1→2)",
        "lookup_contractor_id",
        "choose_receiver",
        "click_next (page 2→3)",
        "add_content",
        "click_next (page 3→4)",
        "upload_files",
        "click_next (page 4→5)",
        "handle_cpr_scan",
        "click_next (page 5→send)",
        "sleep_60",
        "send_message",
    ]

    # Execute each step in sequence
    skip_steps = False
    for i, step in enumerate(
        pipeline[:-3]
    ):  # Exclude the last three steps from conditional skipping
        name = step_names[i] if i < len(step_names) else f"step_{i}"
        try:
            logger.info("[EDI] Step %d/%d: %s", i + 1, len(pipeline) - 3, name)
            if skip_steps:
                logger.info("[EDI] Skipping %s (already sent).", name)
                continue

            result = step(context)
            if result:
                logger.info(
                    "[EDI] %s returned True — skipping remaining steps until last three.",
                    name,
                )
                skip_steps = True
            else:
                logger.info("[EDI] %s done.", name)
        except BusinessError:
            # A broken business rule is for a human to resolve, not a
            # failure of the step. Wrapping it would lose that.
            raise
        except Exception as e:
            logger.error("[EDI] Step %d (%s) failed: %s", i + 1, name, e)
            raise RuntimeError(f"EDI step '{name}' failed: {e}") from e

    # Always run the last three steps
    for step in pipeline[-3:]:
        try:
            step(context)
        except BusinessError:
            raise
        except Exception as e:
            logger.error(
                "Step %s failed: %s",
                step.__name__ if hasattr(step, "__name__") else step,
                e,
            )
            raise RuntimeError(
                f"Step {step.__name__ if hasattr(step, '__name__') else step} failed: {e}"
            ) from e

    return context.receipt_path
