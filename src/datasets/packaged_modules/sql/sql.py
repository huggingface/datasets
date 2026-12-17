import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, Union

import pandas as pd
import pyarrow as pa

import datasets
import datasets.config
from datasets.builder import Key
from datasets.features.features import require_storage_cast
from datasets.fingerprint import Hasher, generate_random_fingerprint
from datasets.table import table_cast
from datasets.utils.py_utils import map_nested


if TYPE_CHECKING:
    import sqlite3

    import sqlalchemy


logger = datasets.utils.logging.get_logger(__name__)


def _bind_type_key(sql_type, dialect):
    from sqlalchemy import types
    from sqlalchemy.sql.type_api import NO_CACHE

    def normalize(key):
        if key is NO_CACHE:
            raise TypeError("SQLAlchemy type has no cache key")
        if isinstance(key, tuple):
            key = tuple(normalize(part) for part in key)
            # SQLAlchemy collects constructor arguments in a set. Canonicalize their order.
            if (
                key
                and isinstance(key[0], type)
                and all(isinstance(part, tuple) and len(part) == 2 and isinstance(part[0], str) for part in key[1:])
            ):
                return key[0], dict(key[1:])
        return key

    def static_key(sql_type):
        cls = type(sql_type)
        if isinstance(sql_type, (types.TypeDecorator, types.UserDefinedType)) or not cls.__module__.startswith(
            "sqlalchemy."
        ):
            if cls.__dict__.get("cache_ok") is not True:
                raise TypeError("Custom SQLAlchemy type has no stable cache key")
        key = sql_type._static_cache_key
        hash(key)  # Reject keys that SQLAlchemy itself cannot use for caching.
        return normalize(key)

    declared_key = static_key(sql_type)
    impl = sql_type.dialect_impl(dialect)
    if isinstance(sql_type, types.TupleType):
        # The compiler dispatches expanding tuple processors from the declared element types.
        children = sql_type.types
    elif isinstance(impl, types.ARRAY):
        children = (impl.item_type,)
    elif isinstance(impl, types.TypeDecorator):
        children = (impl.impl,)
    else:
        children = ()
    return (
        declared_key,
        static_key(impl),
        # SQLite's date/time storage format is absent from its static type key.
        getattr(impl, "_storage_format", None),
        tuple(_bind_type_key(child, dialect) for child in children),
    )


@dataclass
class SqlConfig(datasets.BuilderConfig):
    """BuilderConfig for SQL."""

    sql: Union[str, "sqlalchemy.sql.Selectable"] = None
    con: Union[str, "sqlalchemy.engine.Connection", "sqlalchemy.engine.Engine", "sqlite3.Connection"] = None
    index_col: Optional[Union[str, list[str]]] = None
    coerce_float: bool = True
    params: Optional[Union[list, tuple, dict]] = None
    parse_dates: Optional[Union[list, dict]] = None
    columns: Optional[list[str]] = None
    chunksize: Optional[int] = 10_000
    features: Optional[datasets.Features] = None

    def __post_init__(self):
        super().__post_init__()
        if self.sql is None:
            raise ValueError("sql must be specified")
        if self.con is None:
            raise ValueError("con must be specified")

    def create_config_id(
        self,
        config_kwargs: dict,
        custom_features: Optional[datasets.Features] = None,
    ) -> str:
        config_kwargs = config_kwargs.copy()
        # Compile Selectable objects to make their hash independent of SQLAlchemy object identities.

        # The process of stringifying is explained here: http://docs.sqlalchemy.org/en/latest/faq/sqlexpressions.html
        sql = config_kwargs["sql"]
        if not isinstance(sql, str):
            if datasets.config.SQLALCHEMY_AVAILABLE and "sqlalchemy" in sys.modules:
                import sqlalchemy

                if isinstance(sql, sqlalchemy.sql.Selectable):
                    engine = sqlalchemy.create_engine(config_kwargs["con"].split("://")[0] + "://")
                    compiled = sql.compile(dialect=engine.dialect)
                    # Effective compiled parameters include explicit overrides; don't hash them twice.
                    params = config_kwargs.pop("params", None)
                    params = params if isinstance(params, Mapping) else {}
                    if any(
                        bind.callable and bind.key not in params and name not in params
                        for bind, name in compiled.bind_names.items()
                    ):
                        # Callable values are only known at execution time. Avoid reusing their cache
                        # rather than evaluating them here and again when executing the query.
                        sql_params = generate_random_fingerprint()
                    else:
                        try:
                            # The same Python values can produce different DBAPI values for different types.
                            bind_types = (
                                Hasher.hash(
                                    tuple(
                                        (name, _bind_type_key(bind.type, engine.dialect))
                                        for bind, name in compiled.bind_names.items()
                                    )
                                )
                                if compiled.bind_names
                                else None
                            )
                        except Exception:
                            # Fall back to a cache miss if type behavior cannot be fingerprinted safely.
                            sql_params = generate_random_fingerprint()
                        else:
                            # DBAPI binary buffers have the same contents as bytes but aren't picklable.
                            sql_params = map_nested(
                                lambda value: value.tobytes() if isinstance(value, memoryview) else value,
                                compiled.construct_params(params=params) if params else compiled.params,
                                map_tuple=True,
                            )
                            if bind_types is not None:
                                sql_params = (sql_params, bind_types)
                    config_kwargs["sql"] = (str(compiled), sql_params)
                else:
                    raise TypeError(
                        f"Supported types for 'sql' are string and sqlalchemy.sql.Selectable but got {type(sql)}: {sql}"
                    )
            else:
                raise TypeError(
                    f"Supported types for 'sql' are string and sqlalchemy.sql.Selectable but got {type(sql)}: {sql}"
                )
        con = config_kwargs["con"]
        if not isinstance(con, str):
            config_kwargs["con"] = id(con)
            logger.info(
                f"SQL connection 'con' of type {type(con)} couldn't be hashed properly. To enable hashing, specify 'con' as URI string instead."
            )

        return super().create_config_id(config_kwargs, custom_features=custom_features)

    @property
    def pd_read_sql_kwargs(self):
        pd_read_sql_kwargs = {
            "index_col": self.index_col,
            "columns": self.columns,
            "params": self.params,
            "coerce_float": self.coerce_float,
            "parse_dates": self.parse_dates,
        }
        return pd_read_sql_kwargs


class Sql(datasets.ArrowBasedBuilder):
    BUILDER_CONFIG_CLASS = SqlConfig

    def _info(self):
        return datasets.DatasetInfo(features=self.config.features)

    def _split_generators(self, dl_manager):
        return [datasets.SplitGenerator(name=datasets.Split.TRAIN, gen_kwargs={})]

    def _cast_table(self, pa_table: pa.Table) -> pa.Table:
        if self.config.features is not None:
            schema = self.config.features.arrow_schema
            if all(not require_storage_cast(feature) for feature in self.config.features.values()):
                # cheaper cast
                pa_table = pa.Table.from_arrays([pa_table[field.name] for field in schema], schema=schema)
            else:
                # more expensive cast; allows str <-> int/float or str to Audio for example
                pa_table = table_cast(pa_table, schema)
        return pa_table

    def _generate_tables(self):
        chunksize = self.config.chunksize
        sql_reader = pd.read_sql(
            self.config.sql, self.config.con, chunksize=chunksize, **self.config.pd_read_sql_kwargs
        )
        sql_reader = [sql_reader] if chunksize is None else sql_reader
        for chunk_idx, df in enumerate(sql_reader):
            pa_table = pa.Table.from_pandas(df)
            yield Key(0, chunk_idx), self._cast_table(pa_table)
