"""批量运行 ODL 本地 Java 与 MinerU 页面路由并保存统一布局。"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import os
import sys
from importlib.metadata import PackageNotFoundError, version as package_version

from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from qy_rag.cli_support import (
    add_pipeline_config_argument, config_mapping, load_pipeline_config, report_cli_error,
)
from types import SimpleNamespace
from qy_rag.ingestion.pdf_discovery import discover_documents
from qy_rag.parsing.excel_parser import (
    EXCEL_SUFFIXES,
    convert_xls_to_xlsx,
    converted_xlsx_path,
    parse_excel,
)
from qy_rag.parsing.markdown_parser import MARKDOWN_SUFFIXES, parse_markdown
from qy_rag.parsing.pdf_converter import (
    CONVERTIBLE_TO_PDF_SUFFIXES,
    IMAGE_SUFFIXES,
    convert_to_pdf,
    converted_pdf_path,
)
from qy_rag.parsing.router import PageRouter
from qy_rag.ingestion.parser_provenance import file_sha256
from qy_rag.storage.database_config import get_database_url


def _installed_parser_versions() -> dict[str, str]:
    versions = {}
    for engine, distribution in (("opendataloader", "opendataloader-pdf"),
                                 ("mineru", "mineru")):
        try:
            versions[engine] = package_version(distribution)
        except PackageNotFoundError:
            versions[engine] = "not-recorded"
    return versions


def main(argv=None) -> int:
    """遍历数据根目录下 source_documents/ 的 PDF 并记录解析运行状态。
    """
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--data-dir', default='data/new')
    add_pipeline_config_argument(cli)
    cli.add_argument('--known-complex', action='append', default=[], metavar='NAME',
                     help='filename or stem of a known complex PDF; may repeat')
    cli.add_argument('--force-mineru', action='store_true',
                     help='route every page to MinerU (debugging only)')
    cli.add_argument('--mineru-tier', choices=['basic', 'standard', 'advanced'], default=None)
    cli.add_argument('--mineru-executable', default=os.getenv('MINERU_EXECUTABLE', 'mineru-kit'),
                     help='path to mineru-kit CLI (possibly separate Conda env)')
    cli.add_argument('--no-geometry-check', action='store_true',
                     help='skip PyMuPDF table geometry cross-check')
    cli.add_argument('--no-cross-page-join', action='store_true',
                     help='disable cross-page header and logical-row stitching')
    cli.add_argument('--fail-on-mineru', action='store_true',
                     help='abort instead of keeping ODL output when MinerU fails')
    cli.add_argument('--database-url', default=get_database_url(),
                     help='record document version and parser artifacts in PostgreSQL')
    cli.add_argument('--business-version', default=None,
                     help='business-facing version label for each source document')
    cli.add_argument('--timeout', type=int, default=3600)
    args = cli.parse_args(argv)

    try:
        config = load_pipeline_config(args.config)
        settings = config_mapping(config.get('pdf'), f'{args.config}: pdf')
        routing = config_mapping(settings.get('routing'), f'{args.config}: pdf.routing')
        mineru_settings = config_mapping(settings.get('mineru'), f'{args.config}: pdf.mineru')
        names = routing.get('known_complex_filenames', [])
        if not isinstance(names, list):
            raise ValueError(f'{args.config}: pdf.routing.known_complex_filenames must be a list')
        pdfs = discover_documents(args.data_dir)
    except (OSError, ValueError) as exc:
        return report_cli_error(exc, exit_code=1)
    if not pdfs:
        return report_cli_error("No supported document input was found", exit_code=1)

    tier = args.mineru_tier or mineru_settings.get('tier', 'basic')
    geometry = not args.no_geometry_check and routing.get('pdf_geometry_crosscheck', True)
    join_tables = (not args.no_cross_page_join) and routing.get('cross_page_table_join', True)

    router = PageRouter(args.data_dir, mineru_tier=tier,
                        mineru_executable=args.mineru_executable,
                        check_pdf_geometry=geometry,
                        join_cross_page_tables=join_tables,
                        allow_mineru_failure=not args.fail_on_mineru,
                        timeout=args.timeout)
    complex_names = {str(x).casefold() for x in
                     (args.known_complex + names)}

    state = None
    database_url = args.database_url
    if database_url:
        try:
            from qy_rag.storage.postgres import PostgresIngestionStateStore
            state = PostgresIngestionStateStore(database_url)
        except (ImportError, RuntimeError) as exc:
            return report_cli_error(exc, exit_code=1)

    failed = 0
    review_required = 0
    try:
        for index, path in enumerate(pdfs, 1):
            print(f'[{index}/{len(pdfs)}] {path.name}', flush=True)
            run_id = None
            try:
                suffix = path.suffix.lower()
                parse_target = path
                force_mineru_for_doc = args.force_mineru
                if suffix in CONVERTIBLE_TO_PDF_SUFFIXES:
                    parse_target = convert_to_pdf(
                        path,
                        converted_pdf_path(path, args.data_dir),
                        timeout=args.timeout,
                    )
                    if suffix in IMAGE_SUFFIXES:
                        force_mineru_for_doc = True
                elif suffix == '.xls':
                    parse_target = convert_xls_to_xlsx(
                        path,
                        converted_xlsx_path(path, args.data_dir),
                        timeout=args.timeout,
                    )

                source_sha256 = file_sha256(parse_target) if state else None
                if state:
                    doc_id = source_sha256[:16]
                    run_id = state.start_run(
                        doc_id, 'parse', source_path=str(parse_target.resolve()),
                        source_sha256=source_sha256, business_version=args.business_version,
                        parser_versions=_installed_parser_versions(),
                        config={'mineru_tier': tier, 'geometry_check': geometry,
                                'cross_page_table_join': join_tables,
                                'force_mineru': force_mineru_for_doc,
                                'timeout': args.timeout,
                                'source_pdf_sha256': source_sha256})
                if suffix in EXCEL_SUFFIXES:
                    rec, layout_path = parse_excel(parse_target, args.data_dir, source_sha256=source_sha256)
                    result = SimpleNamespace(
                        doc_id=rec.doc_id, parser=rec.parser, layout_path=layout_path,
                        manifest_path=None, escalated_pages=[], mineru_error=None,
                    )
                elif suffix in MARKDOWN_SUFFIXES:
                    rec, layout_path = parse_markdown(parse_target, args.data_dir, source_sha256=source_sha256)
                    result = SimpleNamespace(
                        doc_id=rec.doc_id, parser=rec.parser, layout_path=layout_path,
                        manifest_path=None, escalated_pages=[], mineru_error=None,
                    )
                else:
                    result = router.parse(
                        parse_target,
                        known_complex=path.name.casefold() in complex_names or
                        path.stem.casefold() in complex_names,
                        force_mineru=force_mineru_for_doc,
                        source_sha256=source_sha256)
                if state:
                    state.record_artifact(run_id, result.doc_id, 'source', 'source_pdf', parse_target,
                                          data_dir=args.data_dir)
                    state.record_artifact(run_id, result.doc_id, 'parse', 'parser_layout',
                                          result.layout_path, data_dir=args.data_dir,
                                          source_paths=[parse_target])
                    if result.manifest_path:
                        state.record_artifact(run_id, result.doc_id, 'parse', 'parser_manifest',
                                              result.manifest_path, data_dir=args.data_dir,
                                              source_paths=[result.layout_path])
                pages = 'all' if not result.escalated_pages else ','.join(map(str, result.escalated_pages))
                parse_status = 'PROCESSED'
                if getattr(result, 'manifest_path', None) and Path(result.manifest_path).is_file():
                    try:
                        manifest_data = json.loads(Path(result.manifest_path).read_text(encoding='utf-8'))
                        if isinstance(manifest_data.get('status'), str):
                            parse_status = manifest_data['status']
                    except (OSError, ValueError):
                        pass
                elif any(getattr(d, 'needs_review', False) for d in getattr(result, 'decisions', ())):
                    parse_status = 'REVIEW_REQUIRED'
                if parse_status == 'REVIEW_REQUIRED':
                    review_required += 1
                print(f'  parser={result.parser} status={parse_status} escalated_pages={pages}', flush=True)
                if getattr(result, 'cache_hit', False):
                    print('  cache=hit', flush=True)
                print(f'  saved={Path(result.layout_path).name}', flush=True)
                if result.mineru_error:
                    print(f'  WARNING MinerU failed, selected parser kept: '
                          f'{result.mineru_error}', flush=True)
                if state:
                    state.finish_run(run_id, status='succeeded',
                                     result={'parser': result.parser,
                                             'parse_status': parse_status,
                                             'escalated_pages': result.escalated_pages})
            except Exception as exc:  # noqa: BLE001 - per-file isolation is intentional
                if state and run_id:
                    state.finish_run(run_id, status='failed', error=exc)
                failed += 1
                print(f'  ERROR: {type(exc).__name__}', flush=True)
    finally:
        if state:
            state.close()

    print(f'Completed: {len(pdfs) - failed} succeeded ({review_required} review_required), {failed} failed')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
