class RawArchiveError(RuntimeError):
    pass


class RawArchiveActorForbidden(RawArchiveError):
    pass


class RawArchiveUnavailable(RawArchiveError):
    pass


class RawRecordNotFound(RawArchiveError):
    pass


class RawRecordIntegrityError(RawArchiveError):
    pass
