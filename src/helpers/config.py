"""Module for general configurations of the process"""

MAX_RETRY = 10

# ----------------------
# Queue population settings
# ----------------------
MAX_CONCURRENCY = 100  # tune based on backend capacity
MAX_RETRIES = 3  # transient failure retries per item
RETRY_BASE_DELAY = 0.5  # seconds (exponential backoff)

# ----------------------
# File settings
# ----------------------
TMP_FOLDER = "C:\\tmp\\tmt"

# ----------------------
# Process dashboard
# ----------------------
PROCESS_NAME = "Frit valg"
PROCESS_STEP_NAME = "Besked til privat tandklinik afsendt og journaliseret"

# ----------------------
# EDI portal CPR scan
# ----------------------
# The portal scans uploaded files for CPR numbers and blocks the wizard
# when it finds one that is not the patient's. The robot does not decide
# what to do about that: it stops, sends nothing, and hands the item to a
# human. Deleting the file in the portal would send a journalforsendelse
# that is quietly missing a document, and confirming it would send
# another person's CPR number to a private clinic.
CPR_SCAN_MISMATCH_MESSAGE = (
    "EDI-portalen fandt et CPR-nummer i et vedhæftet dokument, som ikke "
    "tilhører patienten. Journalforsendelsen er IKKE sendt."
)
CPR_SCAN_MISMATCH_CODE = (
    "Find dokumentet på patienten i Solteq og fjern det fra patientens "
    "dokumenter, hvis det ikke hører til. Genstart derefter processen. "
    "Robotten sender journalforsendelsen, når der ikke længere er "
    "dokumenter med et forkert CPR-nummer."
)
