"""Agent Loop —— 修复宿主（M5）的循环部分（design §1.4.2）。

三块：

- :mod:`forgepilot.host.agent.loop` —— 四步编排与产物事件
- :mod:`forgepilot.host.agent.steps` —— 四步各自的执行
- :mod:`forgepilot.host.agent.opinion_consumer` —— 意见消费与启发式判定

边界：只经插件触达外部；不写工单状态；不写意见状态。
"""
