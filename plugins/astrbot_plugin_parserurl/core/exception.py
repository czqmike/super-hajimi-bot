class ParseException(Exception):
    """异常基类"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class TipException(ParseException):
    """提示异常"""

    pass


class DownloadException(ParseException):
    """下载异常"""

    def __init__(self, message: str | None = None):
        super().__init__(message or "媒体下载失败")


class DownloadLimitException(DownloadException):
    """下载超过限制异常"""

    pass


class SizeLimitException(DownloadLimitException):
    """下载大小超过限制异常"""

    def __init__(
        self,
        actual_size_mb: float | None = None,
        max_size_mb: int | None = None,
    ):
        self.actual_size_mb = actual_size_mb
        self.max_size_mb = max_size_mb
        if actual_size_mb is not None and max_size_mb is not None:
            msg = f"媒体大小 {actual_size_mb:.2f} MB 超过配置限制 {max_size_mb} MB，取消下载"
        elif max_size_mb is not None:
            msg = f"媒体大小超过配置限制 {max_size_mb} MB，取消下载"
        else:
            msg = "媒体大小超过配置限制，取消下载"
        super().__init__(msg)


class DurationLimitException(DownloadLimitException):
    """下载时长超过限制异常"""

    def __init__(
        self,
        duration_seconds: float | None = None,
        max_minutes: int | None = None,
    ):
        self.duration_seconds = duration_seconds
        self.max_minutes = max_minutes
        if duration_seconds is not None and max_minutes is not None:
            msg = f"媒体时长 {duration_seconds / 60:.1f} 分钟超过配置限制 {max_minutes} 分钟，取消下载"
        elif max_minutes is not None:
            msg = f"媒体时长超过配置限制 {max_minutes} 分钟，取消下载"
        else:
            msg = "媒体时长超过配置限制，取消下载"
        super().__init__(msg)


class VideoDownloadSkippedException(DownloadLimitException):
    """按当前搬运等级跳过视频下载"""

    def __init__(self):
        super().__init__("按搬运等级配置跳过视频下载")


class ZeroSizeException(DownloadException):
    """下载大小为 0 异常"""

    def __init__(self):
        super().__init__("媒体大小为 0, 取消下载")


class RedirectException(DownloadException):
    """下载重定向异常"""

    def __init__(self):
        super().__init__("媒体链接重定向时出现异常")
