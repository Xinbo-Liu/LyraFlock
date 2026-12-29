"""组织 Settings 扁平字段的线性分域继承链；应用和部署工具只从 ``app.settings.config`` 导入公共 API。

各 section 只负责声明一段连续字段及其同源元数据，最终模型仍在 ``app.settings.models`` 内部组合。
应用代码和部署工具应从 facade 导入 ``Settings`` 与加载、投影接口，不把内部组合点当成第二条配置入口。
"""
