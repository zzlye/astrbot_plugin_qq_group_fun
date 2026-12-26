"""仅让本插件的可信身份留在系统层，不关闭其他插件的缓存优化。"""

from functools import wraps
import sys


def keep_system_identity(handler):
    """标记本插件的身份处理器，避免依赖名称猜测其他插件用途。"""
    handler._qq_chat_identity_keep_system = True
    return handler


def install_astrna_compat():
    """兼容已加载的 AstrNa；未安装时无操作，卸载时只恢复自己包装的方法。"""
    module = next((value for name, value in tuple(sys.modules.items())
                   if name.endswith('.astrbot_plugin_AstrNa.astrna.modules.dynamic_system_prompt')), None)
    if module is None:
        return None
    cls = getattr(module, 'DynamicSystemPromptModule', None)
    original = getattr(cls, '_run_wrapped_handler', None)
    call_handler = getattr(module, 'call_handler_with_compatible_args', None)
    if not callable(original) or not callable(call_handler):
        return None
    if getattr(original, '_qq_chat_identity_guard', False):
        return None

    @wraps(original)
    async def guarded(current, handler, original_handler, event, req, *args, **kwargs):
        if getattr(original_handler, '_qq_chat_identity_keep_system', False):
            # 身份事实不能降为可与正文混淆的临时用户内容，也不进入缓存学习状态。
            return await call_handler(original_handler, event, req, args, kwargs, current.logger)
        return await original(current, handler, original_handler, event, req, *args, **kwargs)

    guarded._qq_chat_identity_guard = True
    cls._run_wrapped_handler = guarded

    def restore():
        # 其他插件后续若再次包装此方法，不能用旧引用覆盖其新逻辑。
        if cls._run_wrapped_handler is guarded:
            cls._run_wrapped_handler = original

    return restore
