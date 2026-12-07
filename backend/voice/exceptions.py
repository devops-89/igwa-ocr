class VoiceError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable

    def event(self) -> dict:
        return {"type": "error", "code": self.code, "message": str(self), "retryable": self.retryable}
