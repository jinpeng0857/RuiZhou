import csv
import pytest
from scripts.process_work_orders import process_work_orders


def test_all_models_keep_case_pairs_parts_and_excel_rows(tmp_path):
    source = tmp_path / "orders.csv"
    rows = [["不吸风", "A", f"原因{i}", f"修复{i}", "泵"] for i in range(18)]
    rows += [rows[0], rows[0][:-1] + ["管"], []]
    rows += [["异响", str(i), "松动", "紧固", ""] for i in range(11)]
    with source.open("w", encoding="utf8", newline="") as stream:
        csv.writer(stream).writerows([["客户描述及要求","设备型号","现场检查","处理方式","更换配件"], *rows])
    result = process_work_orders(source, split_by_topic_dir=tmp_path)
    assert len(result["split_files"]) == 2
    body = (tmp_path / "wiki_suction.md").read_text("utf8")
    assert body.count("### 案例") == 19
    assert "现场检查：原因17；处理方式：修复17" in body
    assert "出现次数：2" in body
    assert "来源行号" in result["output_path"].read_text("utf-8-sig")
    assert "23" in result["output_path"].read_text("utf-8-sig")
    (tmp_path / "wiki_suction.md").write_text(body.replace("status: unverified", "status: verified"), "utf8")
    with pytest.raises(FileExistsError):
        process_work_orders(source, split_by_topic_dir=tmp_path)

def test_long_case_stays_in_one_child():
    from langchain_core.documents import Document
    from qy_rag.ingestion.chunk_pipeline import split_documents

    text = "案例编号：3；机型：A；主题：异响；故障现象：异响；现场检查：" + "松动。" * 200 + "；处理方式：紧固；更换配件：无；出现次数：1"
    doc = Document(page_content=text, metadata={"doc_id": "a", "heading_path": ["案例 3"]})
    assert [c.page_content for c in split_documents([doc], chunk_size=100).children] == [text]


def test_customer_details_removed_from_case_and_metadata(tmp_path):
    source = tmp_path / "sample.csv"
    source.write_text("""设备型号,客户描述及要求,现场检查,处理方式
A（示例有限公司）,示例有限公司中山路123号，王先生13812345678，不吸风,松动,紧固
B,不吸风,漏气,更换气管""", "utf8")
    result = process_work_orders(source, split_by_topic_dir=tmp_path)
    assert len(result["split_files"]) == 1
    body = result["split_files"][0].read_text("utf8")
    assert all(v not in body for v in ("有限公司", "中山路", "王先生", "13812345678"))
    assert "机型：A" in body and "机型：B" in body


def test_topic_examples_and_model_scope(tmp_path):
    from qy_rag.parsing.markdown_parser import parse_markdown
    from qy_rag.ingestion.structured_chunking import build_structured_documents
    source = tmp_path / "input.csv"
    source.write_text("""设备型号,客户描述及要求,现场检查,处理方式
A,送料异常,松动,紧固
B,送料异常,变形,更换
C,气管漏气,破裂,换管""", "utf8")
    process_work_orders(source, split_by_topic_dir=tmp_path)
    assert (tmp_path / "wiki_air.md").exists()
    record, _ = parse_markdown(tmp_path / "wiki_feed.md", tmp_path)
    docs = build_structured_documents(record)
    assert [d.metadata["applicable_models"] for d in docs] == [["A"], ["B"]]

def test_contact_name_and_placeholder_model(tmp_path):
    source = tmp_path / "case.csv"
    source.write_text("设备型号,客户描述及要求,现场检查,处理方式\n序列号，,报警 联系人:张小明 联系电话:13812345678,松动,紧固", "utf8")
    result = process_work_orders(source, split_by_topic_dir=tmp_path)
    text = result["split_files"][0].read_text("utf8")
    assert "张小明" not in text and "机型：未标注机型" in text
