from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Tick(_message.Message):
    __slots__ = ("symbol", "price", "timestamp_ms", "bid", "ask", "volume")
    SYMBOL_FIELD_NUMBER: _ClassVar[int]
    PRICE_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_MS_FIELD_NUMBER: _ClassVar[int]
    BID_FIELD_NUMBER: _ClassVar[int]
    ASK_FIELD_NUMBER: _ClassVar[int]
    VOLUME_FIELD_NUMBER: _ClassVar[int]
    symbol: str
    price: float
    timestamp_ms: int
    bid: float
    ask: float
    volume: float
    def __init__(self, symbol: _Optional[str] = ..., price: _Optional[float] = ..., timestamp_ms: _Optional[int] = ..., bid: _Optional[float] = ..., ask: _Optional[float] = ..., volume: _Optional[float] = ...) -> None: ...

class OrderRequest(_message.Message):
    __slots__ = ("action", "client_order_id", "strategy", "venue", "symbol", "side", "type", "time_in_force", "quantity", "limit_price", "stop_price", "reduce_only", "created_ms", "sent_ms", "reference_price", "post_only")
    class Action(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = ()
        NEW: _ClassVar[OrderRequest.Action]
        CANCEL: _ClassVar[OrderRequest.Action]
    NEW: OrderRequest.Action
    CANCEL: OrderRequest.Action
    ACTION_FIELD_NUMBER: _ClassVar[int]
    CLIENT_ORDER_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_FIELD_NUMBER: _ClassVar[int]
    VENUE_FIELD_NUMBER: _ClassVar[int]
    SYMBOL_FIELD_NUMBER: _ClassVar[int]
    SIDE_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    TIME_IN_FORCE_FIELD_NUMBER: _ClassVar[int]
    QUANTITY_FIELD_NUMBER: _ClassVar[int]
    LIMIT_PRICE_FIELD_NUMBER: _ClassVar[int]
    STOP_PRICE_FIELD_NUMBER: _ClassVar[int]
    REDUCE_ONLY_FIELD_NUMBER: _ClassVar[int]
    CREATED_MS_FIELD_NUMBER: _ClassVar[int]
    SENT_MS_FIELD_NUMBER: _ClassVar[int]
    REFERENCE_PRICE_FIELD_NUMBER: _ClassVar[int]
    POST_ONLY_FIELD_NUMBER: _ClassVar[int]
    action: OrderRequest.Action
    client_order_id: str
    strategy: str
    venue: str
    symbol: str
    side: int
    type: int
    time_in_force: int
    quantity: float
    limit_price: float
    stop_price: float
    reduce_only: bool
    created_ms: int
    sent_ms: int
    reference_price: float
    post_only: bool
    def __init__(self, action: _Optional[_Union[OrderRequest.Action, str]] = ..., client_order_id: _Optional[str] = ..., strategy: _Optional[str] = ..., venue: _Optional[str] = ..., symbol: _Optional[str] = ..., side: _Optional[int] = ..., type: _Optional[int] = ..., time_in_force: _Optional[int] = ..., quantity: _Optional[float] = ..., limit_price: _Optional[float] = ..., stop_price: _Optional[float] = ..., reduce_only: _Optional[bool] = ..., created_ms: _Optional[int] = ..., sent_ms: _Optional[int] = ..., reference_price: _Optional[float] = ..., post_only: _Optional[bool] = ...) -> None: ...

class OrderUpdate(_message.Message):
    __slots__ = ("client_order_id", "strategy", "venue", "symbol", "side", "status", "quantity", "filled_quantity", "average_price", "commission", "fee_quantity", "venue_order_id", "message", "timestamp_ms")
    CLIENT_ORDER_ID_FIELD_NUMBER: _ClassVar[int]
    STRATEGY_FIELD_NUMBER: _ClassVar[int]
    VENUE_FIELD_NUMBER: _ClassVar[int]
    SYMBOL_FIELD_NUMBER: _ClassVar[int]
    SIDE_FIELD_NUMBER: _ClassVar[int]
    STATUS_FIELD_NUMBER: _ClassVar[int]
    QUANTITY_FIELD_NUMBER: _ClassVar[int]
    FILLED_QUANTITY_FIELD_NUMBER: _ClassVar[int]
    AVERAGE_PRICE_FIELD_NUMBER: _ClassVar[int]
    COMMISSION_FIELD_NUMBER: _ClassVar[int]
    FEE_QUANTITY_FIELD_NUMBER: _ClassVar[int]
    VENUE_ORDER_ID_FIELD_NUMBER: _ClassVar[int]
    MESSAGE_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_MS_FIELD_NUMBER: _ClassVar[int]
    client_order_id: str
    strategy: str
    venue: str
    symbol: str
    side: int
    status: int
    quantity: float
    filled_quantity: float
    average_price: float
    commission: float
    fee_quantity: float
    venue_order_id: str
    message: str
    timestamp_ms: int
    def __init__(self, client_order_id: _Optional[str] = ..., strategy: _Optional[str] = ..., venue: _Optional[str] = ..., symbol: _Optional[str] = ..., side: _Optional[int] = ..., status: _Optional[int] = ..., quantity: _Optional[float] = ..., filled_quantity: _Optional[float] = ..., average_price: _Optional[float] = ..., commission: _Optional[float] = ..., fee_quantity: _Optional[float] = ..., venue_order_id: _Optional[str] = ..., message: _Optional[str] = ..., timestamp_ms: _Optional[int] = ...) -> None: ...

class Account(_message.Message):
    __slots__ = ("venue", "equity", "cash", "currency", "exposure", "day_start_equity", "positions", "timestamp_ms")
    class PositionsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...
    VENUE_FIELD_NUMBER: _ClassVar[int]
    EQUITY_FIELD_NUMBER: _ClassVar[int]
    CASH_FIELD_NUMBER: _ClassVar[int]
    CURRENCY_FIELD_NUMBER: _ClassVar[int]
    EXPOSURE_FIELD_NUMBER: _ClassVar[int]
    DAY_START_EQUITY_FIELD_NUMBER: _ClassVar[int]
    POSITIONS_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_MS_FIELD_NUMBER: _ClassVar[int]
    venue: str
    equity: float
    cash: float
    currency: str
    exposure: float
    day_start_equity: float
    positions: _containers.ScalarMap[str, float]
    timestamp_ms: int
    def __init__(self, venue: _Optional[str] = ..., equity: _Optional[float] = ..., cash: _Optional[float] = ..., currency: _Optional[str] = ..., exposure: _Optional[float] = ..., day_start_equity: _Optional[float] = ..., positions: _Optional[_Mapping[str, float]] = ..., timestamp_ms: _Optional[int] = ...) -> None: ...

class ExternalData(_message.Message):
    __slots__ = ("source", "timestamp_ms", "values", "tags")
    class ValuesEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: float
        def __init__(self, key: _Optional[str] = ..., value: _Optional[float] = ...) -> None: ...
    class TagsEntry(_message.Message):
        __slots__ = ("key", "value")
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    SOURCE_FIELD_NUMBER: _ClassVar[int]
    TIMESTAMP_MS_FIELD_NUMBER: _ClassVar[int]
    VALUES_FIELD_NUMBER: _ClassVar[int]
    TAGS_FIELD_NUMBER: _ClassVar[int]
    source: str
    timestamp_ms: int
    values: _containers.ScalarMap[str, float]
    tags: _containers.ScalarMap[str, str]
    def __init__(self, source: _Optional[str] = ..., timestamp_ms: _Optional[int] = ..., values: _Optional[_Mapping[str, float]] = ..., tags: _Optional[_Mapping[str, str]] = ...) -> None: ...
