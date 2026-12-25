"""字段值识别测试。

真实案例回归：用户说「CS24090 上个月做了多少工单」。
CS24090 是 machine（设备号），不是 Cell（车间）。
如果模型猜成 Cell，SQL 返回 0 行——这是最隐蔽的错答。
"""

from __future__ import annotations

import pytest

from app.semantic.values import ValueIndex

# 与真实数据库一致的枚举值
ENUM_VALUES = {
    ("DPS_His_confirm", "Cell"): [
        "Porocoat",
        "Clean & Package",
        "Knee-Femur",
        "Knees _Capacity Proj",
        "Knee- Ti Tray",
        "Heads/Shoulder",
        "HA Coating",
        "Trial/Plastic",
        "Hip Stems",
        "Shell",
        "Trauma/Spine",
        "Anodize",
    ],
    ("DPS_His_confirm", "ops"): ["0010", "0050", "0200", "1000", "2000"],
    ("DPS_His_confirm", "scrap_code"): ["S001", "S002", "S031"],
    ("DPS_His_confirm", "Plant"): ["CN10"],
}


@pytest.fixture(scope="module")
def index() -> ValueIndex:
    return ValueIndex.build(enum_values=ENUM_VALUES)


class TestTheRealCase:
    """用户直接给的设备号。"""

    def test_machine_code_resolves_to_machine_not_cell(self, index):
        res = index.resolve("CS24090")
        assert res is not None
        assert res.field.column == "machine"
        assert res.field.column != "Cell"

    def test_machine_is_unique(self, index):
        res = index.resolve("CS24090")
        assert res is not None and res.unique

    def test_from_natural_language(self, index):
        hits = index.resolve_all("CS24090 上个月做了多少工单")
        assert len(hits) == 1
        assert hits[0].field.column == "machine"
        assert hits[0].token == "CS24090"


class TestPatternDisambiguation:
    """971 前缀同时是 WO（12 位）与 machine（11 位）——必须靠长度区分。"""

    def test_12_digit_is_work_order(self, index):
        res = index.resolve("971100770298")
        assert res is not None
        assert res.field.column == "WO"

    def test_11_digit_is_machine(self, index):
        res = index.resolve("97120610003")
        assert res is not None
        assert res.field.column == "machine"

    def test_work_center_not_machine(self, index):
        """H131 是工作中心（字母+3 位），不是设备号。"""
        res = index.resolve("H131")
        assert res is not None
        assert res.field.column == "work_center"

    def test_cost_center(self, index):
        res = index.resolve("K8180")
        assert res is not None
        assert res.field.column == "Cost_center"

    def test_batch_d_format(self, index):
        res = index.resolve("D26111343")
        assert res is not None
        assert res.field.column == "Batch"

    def test_product(self, index):
        res = index.resolve("MS150400103-21")
        assert res is not None
        assert res.field.column == "Product"

    def test_routing(self, index):
        res = index.resolve("50007498")
        assert res is not None
        assert res.field.column == "Routing"

    def test_user_id(self, index):
        res = index.resolve("152046957")
        assert res is not None
        assert res.field.column == "user_id"


class TestEnumValues:
    def test_cell_name(self, index):
        res = index.resolve("Porocoat")
        assert res is not None
        assert res.field.column == "Cell"
        assert res.confidence == "high"

    def test_cell_with_spaces(self, index):
        res = index.resolve("Knees _Capacity Proj")
        assert res is not None
        assert res.field.column == "Cell"

    def test_cell_inside_chinese_sentence(self, index):
        hits = index.resolve_all("Porocoat车间上个月报废率")
        assert any(h.field.column == "Cell" and h.token == "Porocoat" for h in hits)

    def test_scrap_code(self, index):
        res = index.resolve("S001")
        assert res is not None
        assert res.field.column == "scrap_code"

    def test_ops_code(self, index):
        res = index.resolve("0010")
        assert res is not None
        assert res.field.column == "ops"

    def test_plant(self, index):
        res = index.resolve("CN10")
        assert res is not None
        assert res.field.column == "Plant"


class TestNoFalsePositives:
    """不能把普通词误判成字段值。"""

    def test_unknown_code(self, index):
        assert index.resolve("XYZ999") is None

    def test_short_token_ignored(self, index):
        assert index.resolve("上个月") is None
        assert index.resolve("AB") is None

    def test_chinese_phrase(self, index):
        assert index.resolve("良率") is None

    def test_number_alone(self, index):
        assert index.resolve("123") is None


class TestPromptHint:
    def test_contains_format_guidance(self, index):
        hint = index.prompt_hint()
        assert "设备号" in hint
        assert "工单号" in hint
        assert "CS25170" in hint  # 样例值
        assert "Porocoat" in hint  # 枚举值

    def test_instructs_not_to_guess(self, index):
        hint = index.prompt_hint()
        assert "形如" in hint


class TestResolutionDescription:
    def test_describe_unique(self, index):
        res = index.resolve("CS24090")
        assert res is not None
        text = res.describe()
        assert "CS24090" in text
        assert "设备号" in text
        assert "machine" in text


class TestAmbiguity:
    def test_reports_alternatives(self):
        """两个字段共享同一批值时，必须报告歧义而不是静默选第一个。"""
        idx = ValueIndex.build(
            enum_values={
                ("DPS_His_confirm", "Cell"): ["Shared Name"],
                ("DPS_His_confirm", "Prod_family"): ["Shared Name"],
            }
        )
        res = idx.resolve("Shared Name")
        assert res is not None
        assert res.unique is False
        assert len(res.alternatives) == 1
        assert res.confidence == "low"
        assert "请确认口径" in res.describe()


class TestJudgeIntegration:
    """模拟模型的实际调用序列。"""

    def test_agent_gets_correct_field_before_correct_sql(self, index):
        """模型若按推荐流程走，会先拿到 machine 再写 SQL。"""
        hits = index.resolve_all("CS24090 上个月做了多少工单")
        field = hits[0].field

        # 正确 SQL 用的是 machine
        correct_sql = (
            f"SELECT COUNT(DISTINCT WO) FROM DPS_His_confirm "
            f"WHERE Cancel=' ' AND [{field.column}] = 'CS24090'"
        )
        assert "machine" in correct_sql

        # 错误 SQL（猜成 Cell）会是什么样——用于对照
        wrong_sql = correct_sql.replace("machine", "Cell")
        assert "Cell" in wrong_sql
        assert wrong_sql != correct_sql
