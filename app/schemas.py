"""A1—A3 请求只接收已登记根/文件编号和受限条件，不接受网页磁盘路径。"""

from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    root_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')
    verify_content: StrictBool = True


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra='forbid')
    extensions: list[Literal['.txt', '.md', '.pdf', '.docx']] = Field(default_factory=list)
    modified_after: AwareDatetime | None = None


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    root_id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,64}$')
    query: str = Field(min_length=1, max_length=1000, strict=True)
    mode: Literal['sparse'] = 'sparse'
    # null 表示全部；正整数不设置人为上限，实际结果受当前资料库规模限制。
    top_k: StrictInt | None = Field(default=10, gt=0)
    filters: SearchFilters = Field(default_factory=SearchFilters)

    # 空白不是可搜索线索；保留长度校验，避免空查询被当作文件名包含所有项。
    @field_validator('query')
    @classmethod
    def trim_query(cls, value):
        if not value.strip():
            raise ValueError('Query must contain non-whitespace characters')
        return value.strip()


class OpenRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['open', 'reveal'] = 'open'
    content_rev: StrictInt = Field(gt=0)
    path_rev: StrictInt = Field(gt=0)
    binding_rev: StrictInt | None = Field(default=None, gt=0)


class RootSelectionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    root_id: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{1,64}$')
    expected_rev: StrictInt | None = Field(default=None, gt=0)


class RootConfirmRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    selection_id: str = Field(min_length=1, max_length=128)
    alias: str = Field(min_length=1, max_length=80)

    # 别名仅供显示，拒绝空白和控制字符；目录路径不由该字段提供。
    @field_validator('alias')
    @classmethod
    def validate_alias(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError('invalid_root_alias')
        return value


class RootActionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['pause', 'resume', 'clear', 'disable']
    expected_rev: StrictInt = Field(gt=0)
