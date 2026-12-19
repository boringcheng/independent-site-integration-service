"""仓储层共享异常。"""


class LeaseLostError(Exception):
    """执行权已失效：任务/分片不存在、不在执行中，或 token/epoch 不匹配。"""


class ShopNotFoundError(Exception):
    """店铺不存在，无法接收对应事件。"""
