"""标识 AI 后端分层包；正式运行端口与生命周期资源由 ``app.composition`` 集中装配。

``app.main`` 负责 HTTP factory，Settings 加载器可直接读取受控私密文件，contract app 可显式选择
内存日志实现；这些构造期例外不建立新的跨层运行装配入口。
"""
