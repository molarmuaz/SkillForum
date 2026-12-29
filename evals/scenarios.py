"""Fixed synthetic workflows, paraphrases and outcome streams for the offline benchmark."""

from dataclasses import dataclass, replace

from skillforum.schemas import Outcome


@dataclass(frozen=True)
class Workflow:
    name: str
    title: str
    description: str
    keywords: tuple[str, ...]
    service: str
    steps: str
    parent: str | None = None


LEAVE = Workflow(
    "leave", "Block casual leave on the calendar", "Reserve an approved absence.",
    ("PTO", "time off", "out of office"), "calendar",
    "Check <DATE> for an existing absence. If none exists, create_event and verify busy status.",
)
DEFECT = Workflow(
    "defect", "File a production defect", "Record a reproducible software problem.",
    ("bug", "incident", "issue tracker"), "tracker",
    "Check for duplicates, call submit_issue for <PROJECT_ID>, and verify the new ticket.",
)

# FTS indexes only title, description, keywords and services. Hold all four fixed
# so the order in each pair measures the effect of evidence, not word choice.
CATALOG = (
    replace(LEAVE, name="draft", steps="Save a draft event and stop before publishing it."),
    LEAVE,
    Workflow(
        "coverage", "Arrange duty coverage", "Hand a shift to an approved backup.",
        ("rota", "on call", "handoff"), "scheduling",
        "Confirm <BACKUP_ROLE>, update_coverage on <SHIFT_ID>, then read back the rota.", "leave",
    ),
    replace(DEFECT, name="preview", steps="Preview the issue form and close it without filing."),
    DEFECT,
    Workflow(
        "expense", "Submit a travel expense", "Request reimbursement for a work trip.",
        ("receipt", "claim", "mileage"), "finance",
        "Check <RECEIPT> for a prior claim. Call submit_expense and confirm the pending status.",
    ),
    Workflow(
        "stock", "Reconcile warehouse quantities", "Compare physical and recorded inventory.",
        ("stock", "discrepancy", "count"), "inventory",
        "Read the last count for <ITEM_ID>. Add receipts and subtract shipments, then compare totals.",
    ),
    Workflow(
        "room", "Book a meeting space", "Reserve a conference room for a group.",
        ("calendar", "availability", "venue"), "facilities",
        "Check <ROOM> at <TIME>. If available, book_room and verify the reservation.",
    ),
    Workflow(
        "digest", "Change delivery frequency", "Update subscription preferences.",
        ("newsletter", "digest", "weekly"), "notifications",
        "Read <SUBSCRIPTION_ID>, update_preferences for cadence, then confirm the change.",
    ),
    Workflow(
        "access", "Request project access", "Ask an owner for permission to join a workspace.",
        ("invite", "membership", "approval"), "directory",
        "Read the current role for <WORKSPACE>. Submit the approved request and check its status.",
    ),
    Workflow(
        "shipment", "Track incoming deliveries", "Look up parcel arrival estimates.",
        ("courier", "shipping", "shipment"), "warehouse",
        "Read the latest scan for <PARCEL_ID>. Compare the estimated arrival with the order.",
    ),
)

# Each query has one relevant parent. Coverage queries also require the linked child hint.
QUERIES = {
    "leave": ("schedule PTO", "reserve time off", "mark an absence"),
    "coverage": ("swap a rota shift", "organize duty handoff", "find on call backup"),
    "defect": ("open a bug", "log a production incident", "submit an issue tracker report"),
    "expense": ("claim trip costs", "refund my mileage", "send a travel receipt"),
    "stock": ("explain a stock discrepancy", "audit inventory counts", "check warehouse balances"),
    "room": ("find conference space", "calendar booking for a group", "reserve a venue"),
    "digest": ("get weekly newsletters", "change my digest cadence", "make alerts less frequent"),
    "access": ("join a project", "get workspace approval", "invite a member"),
    "shipment": ("where is my parcel", "check shipping estimates", "trace a warehouse delivery"),
}

# A full-weight false report and a lower-confidence self-report are separate controls.
PAIRS = (("leave", "draft", "PTO", "test"), ("defect", "preview", "defect", "agent_self"))
HISTORY = (Outcome.skill_wrong,) * 5 + (Outcome.worked,) * 100
FAULTS = (
    ("401", Outcome.env_or_auth_error),
    ("403", Outcome.env_or_auth_error),
    ("429", Outcome.env_or_auth_error),
    ("tool unavailable", Outcome.missing_tool),
)
DRIFT = (Outcome.skill_wrong,) * 6
