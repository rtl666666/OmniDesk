# 客服处理规范

product、order、technical、aftersales 分别约束商品、订单、设备排障和售后。SkillManager 读取各目录的 SKILL.md，可按角色、关键词及生效日期选择提示。管理员通过 GET /skills、GET /skills/history 和 POST /skills/reload 查看和刷新。提示只用于可选模型环节，权限、状态、金额、确认及幂等均由服务端强制执行。
