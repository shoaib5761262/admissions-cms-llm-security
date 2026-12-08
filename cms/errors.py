class CMSError(Exception):
    """Base class for errors that should be shown to the user, not crash the app."""


class ValidationError(CMSError):
    """Input is missing or not acceptable."""


class StateError(CMSError):
    """The action is not allowed in the record's current state."""


class PaymentError(CMSError):
    """A payment callback was rejected."""
