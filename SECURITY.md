# 安全说明

## 不要提交 config.json

`config.json` 里保存着弹弹play 开放平台的 `AppId` / `AppSecret`，已在 `.gitignore` 中排除。

需要改配置时，复制 `config.example.json` 为 `config.json` 再修改。

## 使用范围

本项目设计为**仅在同一局域网内使用**，默认监听 `0.0.0.0:8000`，
不包含任何外网穿透、账号体系或权限校验。

**不要把这个端口直接映射到公网。**

## 报告问题

发现安全问题请提 Issue。
