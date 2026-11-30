# 本地真实论文接口测试

启动：在项目根目录运行 `sh scripts/start-local-test.sh`。需要 `.env` 中的 MinerU 和 DeepSeek 密钥。

- API: http://127.0.0.1:8080
- Swagger: http://127.0.0.1:8080/docs
- 论文文件服务: http://127.0.0.1:8765 （仅本机）
- 论文副本: `local/real-paper-tests/`
- 任务和报告: `local/runtime/tasks/<task_id>/report.pdf`

导入同目录 `real-papers.postman_collection.json`，每篇都有提交、状态、日志请求。提交后脚本自动保存任务 ID；本地集合已填入本次测试 ID，可直接查询。再次提交会创建新任务并调用付费模型。

云端集合：https://go.postman.co/collection/46161350-37d79a1e-b5e2-48e8-aa6d-6097e569c7eb
云端集合根目录另外保存了三个“本次已提交”查询，可直接检查本次任务，无需重复提交。

## 论文来源与参数

来源：用户指定的网络卷“平台测试数据/精选论文_最高最低_重合问题/PDF”。选取后复制到当前项目，未移动原文件。

|文件|题目|页数|学位/专业|完成年月|
|---|---|---|---|---|
|1DQOgHXRGAmiVDDbHz9c.pdf|变阶数次扩散方程的反问题研究|84|学术硕士/数学|2026-01，封面核实|
|irMe7FsvjmpTyMGah2iD.pdf|基于视觉感知的舱内热舒适实时检测方法研究|87|专业硕士/电子信息|2026-06，测试假设，封面隐藏|
|x69JGZJqJRMFBNGlIIbUu.pdf|某p集团投资效率优化策略研究|80|专业硕士/工商管理|2026-06，测试假设，封面隐藏|

三个任务使用 deepseek-flash。专业来源于原目录对应表，并核对了可见封面信息。

接口测试由 Postman Newman 运行（桌面控制连接超时）；首次执行结果保存在 `local/real-paper-tests/newman-results.json`。这些本地材料和密钥均不纳入 Git 或 Docker 镜像。

## 本次执行结果

- 首轮提交、状态、日志：9次请求，18项断言通过。
- 最终任务：工商管理成功，PDF共16页；数学和电子信息在模型自动纠错后仍存在无效证据引用，任务失败并返回错误，未生成PDF。
- 数学论文曾遇到MinerU下载连接超时，自动重试后解析成功。
- 详细记录：`local/real-paper-tests/task-results.json`、`final-results.json`。
- 这说明接口调用与PDF成功路径可用，但真实模型输出的证据引用稳定性仍需改进，不能视为三篇评审全部通过。
