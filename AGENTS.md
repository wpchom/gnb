# AGENTS.md

工程介绍见 README.md / README_CN.md。本文件只列约束。

- **执行建议**：多步骤任务时尽可能使用subagent方式执行。

## 工程约束

- **第一性原理**：始终以最优方案设计，不考虑历史兼容、不做旧代码兜底，不保留任何历史债务。

- **Clean Code**：以易读、易维护、易扩展为准，遵循 SOLID 原则、DRY、命名清晰、函数小而专注、减少嵌套、可测试优先等原则（参考《Clean Code: A Handbook of Agile Software Craftsmanship》，中译《代码整洁之道》）。

- **设计模式**：优先复用成熟模式，参考 <https://refactoringguru.cn/design-patterns>。


## 代码约束

- **无数值上限**：框架代码里不出现"最多 N 个"的容量常量

### C

- **注释**：用 Doxygen 标准格式，只写代码本身看不出的内容，语言精简。

- **框架无全局态**：框架设计要完全可复用、可重入——不留文件级 `static` 可变状态，也不做进程级注册表。

### Python

- 不留 `__pycache__` 目录和 `.pyc` 文件，不产生 `.pytest_cache`。
