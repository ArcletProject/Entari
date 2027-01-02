import functools
import operator
import os
import sys
from collections.abc import Callable
from dataclasses import MISSING, Field, asdict, dataclass, fields, is_dataclass
from dataclasses import field as _field
from datetime import date, datetime
from inspect import Signature
from pathlib import Path
from typing import Any, ForwardRef, Literal, TypeVar, get_args, overload
from typing_extensions import dataclass_transform

from tarina import generic_isinstance
from tarina.generic import get_origin, origin_is_union
from tarina.signature import merge_cls_and_parent_ns

from ..action import ConfigModelAction
from ..schema import SchemaGenerator
from ..util import store_field_description

_available_dc_attrs = set(Signature.from_callable(dataclass).parameters.keys())
_available_field_attrs = set(Signature.from_callable(Field).parameters.keys())

C = TypeVar("C")
_T = TypeVar("_T")

# fmt: off


@overload
def field(*, default: _T, init: bool = True, repr: bool = True, description: str | None = None, hash: bool | None = None, compare: bool = True, metadata: dict[str, Any] | None = None) -> _T: ...  # noqa: E501


@overload
def field(*, default_factory: Callable[[], _T], init: bool = True, repr: bool = True, description: str | None = None, hash: bool | None = None, compare: bool = True, metadata: dict[str, Any] | None = None) -> _T: ...  # noqa: E501


@overload
def field(*, init: bool = True, repr: bool = True, description: str | None = None, hash: bool | None = None, compare: bool = True, metadata: dict[str, Any] | None = None) -> Any: ...  # noqa: E501


def field(*, default=MISSING, default_factory=MISSING, init=True, repr=True, description=None, hash=None, compare=True, metadata=None):  # noqa: E501  # type: ignore
    if default is not MISSING and default_factory is not MISSING:
        raise ValueError("cannot specify both default and default_factory")
    data: dict = {"default": default, "default_factory": default_factory, "init": init, "repr": repr, "hash": hash, "compare": compare, "metadata": metadata, "kw_only": True}  # noqa: E501
    if sys.version_info >= (3, 14):
        data["doc"] = description
    else:
        _metadata = {"description": description} if metadata is None else {**metadata, "description": description}
        data["metadata"] = _metadata
    return Field(**{k: v for k, v in data.items() if k in _available_field_attrs})

# fmt: on


@dataclass_transform(kw_only_default=True, field_specifiers=(field, _field))
class BasicConfModel:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)

    def __init_subclass__(cls, **kwargs):
        dataclass(**({k: v for k, v in (kwargs | {"kw_only": True}).items() if k in _available_dc_attrs}))(cls)
        store_field_description(cls, cls.__dataclass_fields__)  # type: ignore
        if "extra" in kwargs:
            extra = kwargs["extra"]
            assert extra in ("allow", "forbid", "ignore"), "extra must be one of 'allow', 'forbid', 'ignore'"
            setattr(cls, "__entari_conf_extra__", extra)


def _evaluate_forward_ref(ref: ForwardRef, types_namespace: dict[str, Any]) -> Any:
    if hasattr(ref, "evaluate"):
        return ref.evaluate(globals=types_namespace, locals=types_namespace)  # type: ignore[attr-defined]
    return ref._evaluate(types_namespace, types_namespace, recursive_guard=frozenset())


def _resolve_type(field_type: Any, types_namespace: dict[str, Any]) -> Any:
    """解析字段类型，处理字符串引用、Python 3.14 ForwardRef 实例与嵌套泛型引用"""
    if isinstance(field_type, str):
        return _evaluate_forward_ref(
            ForwardRef(field_type, is_argument=True, is_class=True),
            types_namespace,
        )
    if isinstance(field_type, ForwardRef):
        return _evaluate_forward_ref(field_type, types_namespace)
    orig = get_origin(field_type)
    args = get_args(field_type)
    if orig is not None and orig is not Literal and args:
        resolved_args = tuple(_resolve_type(arg, types_namespace) for arg in args)
        if resolved_args != args:
            if origin_is_union(orig):
                return functools.reduce(operator.or_, resolved_args)
            return orig[resolved_args[0]] if len(resolved_args) == 1 else orig[resolved_args]
    return field_type


def _validate_union_type(value: Any, union_type: Any) -> tuple[bool, Any]:
    """验证 Union 类型，返回 (是否成功, 验证后的值)"""
    args = get_args(union_type)
    non_none_args = tuple(tp for tp in args if tp is not type(None))

    # 如果值为 None 且 Union 包含 NoneType，则直接返回
    if value is None and type(None) in args:
        return True, None

    for arg_type in non_none_args:
        try:
            if is_dataclass(arg_type):
                if isinstance(value, dict):
                    validated_value = _nested_validate(value, arg_type)
                    return True, validated_value
                elif generic_isinstance(value, arg_type):
                    return True, value
            elif generic_isinstance(value, arg_type):
                return True, value
            else:
                validated_value = _validate_complex_type(value, arg_type)
                if validated_value is not None:
                    return True, validated_value
        except (TypeError, ValueError, AttributeError):
            continue

    return False, value


def _validate_complex_type(value: Any, tp: Any) -> Any:
    """验证复杂类型（list, dict, set, tuple 等）"""
    orig_tp = get_origin(tp)

    if orig_tp is list and isinstance(value, list):
        args = get_args(tp)
        if args and is_dataclass(args[0]):
            return [_nested_validate(d, args[0]) for d in value]
        elif args:
            return [_validate_single_value(d, args[0]) for d in value]
        return value

    elif orig_tp is set and isinstance(value, set | list):
        args = get_args(tp)
        if args and is_dataclass(args[0]):
            return {_nested_validate(d, args[0]) for d in value}
        elif args:
            return {_validate_single_value(d, args[0]) for d in value}
        return set(value) if isinstance(value, list) else value

    elif orig_tp is dict and isinstance(value, dict):
        args = get_args(tp)
        if len(args) >= 2 and is_dataclass(args[1]):
            return {k: _nested_validate(v, args[1]) for k, v in value.items()}
        elif len(args) >= 2:
            return {k: _validate_single_value(v, args[1]) for k, v in value.items()}
        return value

    elif orig_tp is tuple and isinstance(value, tuple | list):
        args = get_args(tp)
        if args:
            result = []
            for i, item in enumerate(value):
                if i < len(args):
                    if is_dataclass(args[i]):
                        result.append(_nested_validate(item, args[i]))
                    else:
                        result.append(_validate_single_value(item, args[i]))
                else:
                    result.append(item)
            return tuple(result)
        return tuple(value) if isinstance(value, list) else value

    return None


def _validate_single_value(value: Any, tp: Any) -> Any:
    """验证单个值"""
    if origin_is_union(get_origin(tp)):
        success, validated = _validate_union_type(value, tp)
        return validated if success else value
    elif is_dataclass(tp):
        if isinstance(value, dict):
            return _nested_validate(value, tp)
        return value
    elif tp is Path or tp == os.PathLike[str]:
        return Path(value)
    elif tp is datetime:
        if isinstance(value, (int, float)):  # noqa: UP038
            return datetime.fromtimestamp(value)
        return datetime.fromisoformat(value)
    elif tp is date:
        if isinstance(value, (int, float)):  # noqa: UP038
            return date.fromtimestamp(value)
        return date.fromisoformat(value)
    elif generic_isinstance(value, tp):
        return value
    else:
        validated = _validate_complex_type(value, tp)
        return validated if validated is not None else value


def _nested_validate(namespace: dict[str, Any], cls_):
    """递归验证嵌套的数据类"""
    result = {}
    types_namespace = {}
    for base in cls_.__mro__[-1::-1]:
        types_namespace = merge_cls_and_parent_ns(base, types_namespace)

    for field_ in fields(cls_):
        if field_.name not in namespace:
            continue

        tp = _resolve_type(field_.type, types_namespace)
        field_.type = tp
        value = namespace[field_.name]

        if origin_is_union(get_origin(tp)):
            success, validated_value = _validate_union_type(value, tp)
            if success:
                result[field_.name] = validated_value
            continue

        validated_value = _validate_single_value(value, tp)
        result[field_.name] = validated_value

    return cls_(**result)


class BasicConfModelAction(ConfigModelAction[BasicConfModel]):
    # fmt: off
    @classmethod
    def load(cls, data: dict[str, Any], t: type[BasicConfModel]) -> BasicConfModel:
        return _nested_validate(data, t)

    # fmt: on
    @classmethod
    def dump(cls, obj: BasicConfModel) -> dict[str, Any]:
        return asdict(obj)  # type: ignore

    @classmethod
    def keys(cls, obj: BasicConfModel) -> list[str]:
        return [field_.name for field_ in fields(obj)]  # type: ignore

    @classmethod
    def schema(cls, t: type[BasicConfModel], ref_root: str = "/") -> dict[str, Any]:
        schema = SchemaGenerator.from_dc(t, ref_root)  # type: ignore
        if hasattr(t, "__entari_conf_extra__"):
            extra = getattr(t, "__entari_conf_extra__")
            if extra == "allow":
                schema["additionalProperties"] = True
            elif extra == "forbid":
                schema["additionalProperties"] = False
        return schema


__all__ = ["BasicConfModel", "field"]
