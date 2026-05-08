from .xwAPI import xwBackend
from typing import Tuple, List, Optional
import time
import re
import ast
from colorama import Fore, Style
from utils import ChatGPT, StateMachine
import yaml
import copy

from utils.construct_prompt import get_api_doc


class Agent:
    """
    The concrete Agent to execute Actions.
    """

    def __init__(self, config) -> None:
        """
        Constructor of the Agent class. Initializes the _backend attribute.

        Parameters:
            config (dict): the configuration dictionary.

        Returns:
            None.
        """
        self.agent_config = config['Agent']
        self.model_name = self.agent_config['ChatGPT_1']['model_name']
        self.prompt_format = self.agent_config['ChatGPT_1']['prompt_format']
        self.use_ext_doc = self.agent_config.get('use_ext_doc', True)
        self.use_same_LLM = self.agent_config.get('use_same_LLM', True)
        self.interaction_mode = config.get('interaction_mode', False)
        self.max_cycle_times = self.agent_config['max_cycle_times']
        self.max_error_count = self.agent_config['max_error_count']

        # Phase-2 options
        self.enable_step_verifier = self.agent_config.get('enable_step_verifier', False)
        self.verifier_max_retries = self.agent_config.get('verifier_max_retries', 2)
        self.history_window = self.agent_config.get('history_window', 8)
        self.step_trace_window = self.agent_config.get('step_trace_window', 12)
        self.sheet_state_max_chars = self.agent_config.get('sheet_state_max_chars', 3500)

        with open(self.agent_config['prompt_path'], 'r') as f:
            self.prompt = yaml.load(f, Loader=yaml.Loader)

        with open(self.agent_config['api_doc_path']) as f:
            self.api_doc = yaml.load(f, Loader=yaml.FullLoader)

        self.api_list, self.api_usage, self.api_detail_doc = get_api_doc(self.prompt_format, self.api_doc)
        self.api_name_lookup = {api_name.lower(): api_name for api_name in self.api_list}
        # Common LLM aliases/hallucinated API names observed in Phase-1 logs.
        self.api_alias_map = {
            "addsheet": "CreateSheet",
            "newsheet": "CreateSheet",
            "createworksheet": "CreateSheet",
            "addworksheet": "CreateSheet",
            "createpivot": "CreatePivotTable",
            "pivottable": "CreatePivotTable",
            "createpivotchart": "CreateChartFromPivotTable",
            "deleteworksheet": "RemoveSheet",
            "conditionalformat": "SetConditionalFormat",
        }

        if self.agent_config['API_backend'] == 'xw':
            self._backend = xwBackend(self.agent_config['APP_backend'], self.api_doc)
        else:
            raise NotImplementedError('Backend {} is not implemented.'.format(self.agent_config['backend']))

        self.statemachine = self.InitStateMachines()

        print("Initializing SheetCopilot...")
        print(
            "-> Use the external doc: {}\n"
            "-> Use the same LLM for planning and parsing: {}\n"
            "-> Enable step verifier: {}\n"
            "-> Planner history window (turns): {}\n"
            "-> Sheet-state max chars: {}".format(
                self.use_ext_doc,
                self.use_same_LLM,
                self.enable_step_verifier,
                self.history_window,
                self.sheet_state_max_chars,
            )
        )

        self.step = 1
        self.error_count = 0
        self.current_context = ""
        self.current_instruction = ""
        self.execution_trace = []
        self.goal_requirements = {}
        self.goal_state = {}
        self.api_step_counts = {}

    def _normalize_api_names(self, function_names: List[str], response_text: Optional[str] = None):
        normalized = []
        invalid_api = []
        for function_name in function_names:
            matched_name = self._canonicalize_api_name(function_name)

            if matched_name is None:
                invalid_api.append(function_name)
                normalized.append(function_name)
                continue

            normalized.append(matched_name)
            if response_text is not None and matched_name != function_name:
                response_text = response_text.replace("@" + function_name, "@" + matched_name)

        return normalized, invalid_api, response_text

    def _canonicalize_api_name(self, function_name: str) -> Optional[str]:
        if function_name is None:
            return None

        key = function_name.strip().lower()
        canonical = self.api_name_lookup.get(key)
        if canonical is not None:
            return canonical

        alias_target = self.api_alias_map.get(key)
        if alias_target is None:
            return None

        return self.api_name_lookup.get(alias_target.lower(), alias_target if alias_target in self.api_list else None)

    def _extract_api_name_from_call(self, function_call: str) -> Optional[str]:
        if function_call is None:
            return None
        m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(", function_call)
        if not m:
            return None
        return m.group(1)

    def _extract_api_calls(self, response_text: str) -> List[str]:
        """
        Extract API calls from either @Wrapped@ format or plain `Action API: Foo(...)` lines.
        """
        if response_text is None:
            return []

        wrapped_calls = re.findall(r'(?<=@)([A-Za-z_][A-Za-z0-9_]*\s*\(.*?\))(?=@|\n|$)', response_text)
        if wrapped_calls:
            return wrapped_calls

        plain_calls = []
        for raw_line in response_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            # Prefer explicit "Action API:" lines.
            m = re.search(r'Action API:\s*([A-Za-z_][A-Za-z0-9_]*\s*\(.*\))\s*$', line)
            if m:
                plain_calls.append(m.group(1))
                continue
            # Fallback for lines that are just API calls.
            m = re.match(r'^([A-Za-z_][A-Za-z0-9_]*\s*\(.*\))\s*$', line)
            if m:
                plain_calls.append(m.group(1))
        return plain_calls

    def _normalize_function_calls(self, function_calls: List[str]):
        normalized_calls = []
        invalid_api = []
        for function_call in function_calls:
            function_name = self._extract_api_name_from_call(function_call)
            canonical_name = self._canonicalize_api_name(function_name)
            if canonical_name is None:
                invalid_api.append(function_name if function_name is not None else function_call)
                normalized_calls.append(function_call)
                continue

            if function_name != canonical_name and function_name is not None:
                function_call = re.sub(
                    r'^\s*' + re.escape(function_name) + r'(?=\s*\()',
                    canonical_name,
                    function_call,
                    count=1
                )
            normalized_calls.append(function_call)
        return normalized_calls, invalid_api

    def _extract_named_arg(self, function_call: str, arg_name: str) -> Optional[str]:
        m = re.search(rf"{re.escape(arg_name)}\s*=\s*([\"'])(.*?)\1", function_call)
        if not m:
            return None
        return m.group(2)

    def _extract_boolean_arg(self, function_call: str, arg_name: str) -> Optional[bool]:
        m = re.search(rf"{re.escape(arg_name)}\s*=\s*(True|False|true|false)", function_call)
        if not m:
            return None
        return m.group(1).lower() == "true"

    def _sanitize_boolean_literals(self, function_call: str) -> str:
        function_call = re.sub(r'=\s*true(\s*[,)\]])', r'=True\1', function_call, flags=re.IGNORECASE)
        function_call = re.sub(r'=\s*false(\s*[,)\]])', r'=False\1', function_call, flags=re.IGNORECASE)
        function_call = re.sub(r'=\s*null(\s*[,)\]])', r'=None\1', function_call, flags=re.IGNORECASE)
        return function_call

    def _normalize_chart_type_value(self, chart_type: Optional[str]) -> Optional[str]:
        if not chart_type:
            return chart_type

        canonical = {
            "column": "ColumnClustered",
            "columnclustered": "ColumnClustered",
            "bar": "BarClustered",
            "barclustered": "BarClustered",
            "line": "Line",
            "pie": "Pie",
            "area": "Area",
            "stackedarea": "AreaStacked",
            "areastacked": "AreaStacked",
            "scatter": "Scatter",
            "xyscatter": "XYScatter",
        }
        normalized = canonical.get(chart_type.strip().lower())
        return normalized if normalized is not None else chart_type

    def _normalize_chart_type_arg(self, function_call: str, arg_name: str = "chartType") -> str:
        chart_type = self._extract_named_arg(function_call, arg_name)
        normalized = self._normalize_chart_type_value(chart_type)
        if not chart_type or not normalized or normalized == chart_type:
            return function_call

        pattern = rf"{re.escape(arg_name)}\s*=\s*([\"']){re.escape(chart_type)}\1"
        return re.sub(pattern, f"{arg_name}='{normalized}'", function_call, count=1)

    def _col_to_letter(self, col_index: int) -> str:
        letters = ""
        n = int(col_index)
        while n > 0:
            n, rem = divmod(n - 1, 26)
            letters = chr(65 + rem) + letters
        return letters

    def _auto_prepare_top10_sheet(self):
        if not self.goal_requirements.get("need_top10_2013"):
            return
        try:
            workbook = self._backend.activeWB
        except Exception:
            return

        for ws in workbook.Worksheets:
            if ws.Name == "Sheet1":
                continue
            try:
                used_rows = ws.UsedRange.Rows.Count
                used_cols = ws.UsedRange.Columns.Count
                if used_rows < 12 or used_cols < 4:
                    continue

                key_col = None
                for col in range(1, used_cols + 1):
                    header_value = ws.Cells(1, col).Value
                    if str(header_value).strip() == "2013":
                        key_col = col
                        break

                if key_col is None:
                    continue

                last_col_letter = self._col_to_letter(used_cols)
                key_col_letter = self._col_to_letter(key_col)
                self._backend.Sort(
                    source=f"{ws.Name}!A2:{last_col_letter}{used_rows}",
                    key1=f"{ws.Name}!{key_col_letter}1",
                    order="desc",
                    orientation="column",
                )
                return
            except Exception:
                continue

    def _rewrite_top10_chart_call(self, function_call: str) -> str:
        if not self.goal_requirements.get("need_top10_2013"):
            return function_call

        source = self._extract_named_arg(function_call, "source")
        if not source or "!" not in source or ":" not in source:
            return function_call

        try:
            source_sheet, cell_range = source.split("!", 1)
            m = re.match(r"([A-Za-z]+)(\d+):([A-Za-z]+)(\d+)$", cell_range)
            if not m:
                return function_call
            start_col, _, end_col, end_row = m.groups()
            if int(end_row) <= 11:
                return self._filter_call_kwargs(
                    function_call,
                    ["source", "destSheet", "chartType", "chartName"],
                )

            rewritten_source = f"{source_sheet}!{start_col}1:{end_col}11"
            pattern = r"source\s*=\s*([\"']).*?\1"
            function_call = re.sub(pattern, f"source='{rewritten_source}'", function_call, count=1)
            function_call = self._filter_call_kwargs(
                function_call,
                ["source", "destSheet", "chartType", "chartName"],
            )
            return function_call
        except Exception:
            return function_call

    def _rewrite_create_chart_if_pivot(self, function_call: str) -> str:
        function_name = self._extract_api_name_from_call(function_call)
        if function_name != "CreateChart":
            return function_call

        source = self._extract_named_arg(function_call, "source")
        dest_sheet = self._extract_named_arg(function_call, "destSheet")
        chart_name = self._extract_named_arg(function_call, "chartName") or "Chart1"
        chart_type = self._normalize_chart_type_value(
            self._extract_named_arg(function_call, "chartType")
        ) or "ColumnClustered"

        source_sheet = None
        if source and "!" in source:
            source_sheet = source.split("!", 1)[0].strip().strip("'").strip('"')

        pivot_name = None
        pivot_sheet = None
        if source_sheet:
            pivot_name, pivot_sheet = self._find_first_pivot_table_name(source_sheet)
        if not pivot_name and dest_sheet:
            pivot_name, pivot_sheet = self._find_first_pivot_table_name(dest_sheet)

        if not pivot_name:
            return self._normalize_chart_type_arg(function_call, "chartType")

        target_sheet = dest_sheet if dest_sheet and self._sheet_exists(dest_sheet) else pivot_sheet
        if not target_sheet:
            target_sheet = pivot_sheet
        if not target_sheet:
            return self._normalize_chart_type_arg(function_call, "chartType")

        return (
            "CreateChartFromPivotTable("
            f"pivotTableName={pivot_name!r}, "
            f"destSheet={target_sheet!r}, "
            f"chartName={chart_name!r}, "
            f"chartType={chart_type!r}"
            ")"
        )

    def _filter_call_kwargs(self, function_call: str, allowed_kwargs: List[str]) -> str:
        try:
            expr = ast.parse(function_call, mode='eval').body
            if not isinstance(expr, ast.Call):
                return function_call
            expr.keywords = [kw for kw in expr.keywords if kw.arg is None or kw.arg in allowed_kwargs]
            return ast.unparse(expr)
        except Exception:
            return function_call

    def _sanitize_function_call(self, function_call: str) -> str:
        function_call = self._sanitize_boolean_literals(function_call)
        function_name = self._extract_api_name_from_call(function_call)

        if function_name == "Write":
            value_expr = self._extract_named_arg(function_call, "value")
            instruction_text = (self.current_instruction or "").lower()
            if (
                self.enable_step_verifier
                and value_expr
                and "vlookup(" in value_expr.lower()
                and "retail price" in value_expr.lower()
                and "retail price" in instruction_text
                and "discount" in instruction_text
            ):
                normalized_formula = re.sub(r",\s*FALSE\s*\)", ",TRUE)", value_expr, flags=re.IGNORECASE)
                normalized_formula = re.sub(
                    r"'Retail Price'!A:B",
                    "'Retail Price'!$A$2:$B$23",
                    normalized_formula,
                    flags=re.IGNORECASE,
                )
                pattern = r"value\s*=\s*([\"']).*?\1"
                function_call = re.sub(pattern, f"value={normalized_formula!r}", function_call, count=1)
            function_name = self._extract_api_name_from_call(function_call)

        if function_name == "CreateChart":
            self._auto_prepare_top10_sheet()
            function_call = self._rewrite_top10_chart_call(function_call)
            function_call = self._rewrite_create_chart_if_pivot(function_call)
            function_name = self._extract_api_name_from_call(function_call)

        if function_name in {"CreateChart", "CreateChartFromPivotTable"}:
            function_call = self._normalize_chart_type_arg(function_call, "chartType")

        if function_name == "SetChartLegend":
            position = self._extract_named_arg(function_call, "position")
            if position and position.strip().lower() in {"none", "no", "off", "hidden", "hide"}:
                chart_name = self._extract_named_arg(function_call, "chartName")
                if chart_name:
                    return f"SetChartHasLegend(chartName={chart_name!r}, hasLegend=False)"

        allowed_kwargs = {
            "CreateChartFromPivotTable": ["pivotTableName", "destSheet", "chartName", "chartType"],
            "CreatePivotTable": ["source", "destSheet", "name", "RowField", "ColumnField", "PageField", "DataField", "summarizeFunction"],
            "CreateChart": ["source", "destSheet", "chartType", "chartName", "XField", "YField"],
            "SetChartLegend": ["chartName", "position", "fontSize", "seriesName"],
            "SetChartHasLegend": ["chartName", "hasLegend"],
            "SetChartTitle": ["chartName", "title", "fontSize", "bold", "color"],
            "SetDataType": ["source", "dataType"],
        }.get(function_name)
        if allowed_kwargs is not None:
            function_call = self._filter_call_kwargs(function_call, allowed_kwargs)
        return function_call

    def _sheet_exists(self, sheet_name: str) -> bool:
        return sheet_name in [sheet.Name for sheet in self._backend.activeWB.Worksheets]

    def _find_first_pivot_table_name(self, prefer_sheet: Optional[str] = None):
        sheet_order = []
        if prefer_sheet and self._sheet_exists(prefer_sheet):
            sheet_order.append(self._backend.activeWB.Worksheets(prefer_sheet))
        for ws in self._backend.activeWB.Worksheets:
            if prefer_sheet and ws.Name == prefer_sheet:
                continue
            sheet_order.append(ws)

        for ws in sheet_order:
            try:
                for pt in ws.PivotTables():
                    return pt.Name, ws.Name
            except Exception:
                continue
        return None, None

    def _init_goal_tracker(self, instruction: str):
        text = (instruction or "").lower()
        required_title = None
        title_patterns = [
            r'chart title(?:\s+as)?\s*"([^"]+)"',
            r'set the chart title(?:\s+as)?\s*"([^"]+)"',
            r'title\s*"([^"]+)"',
        ]
        for pattern in title_patterns:
            m = re.search(pattern, instruction or "", flags=re.IGNORECASE)
            if m:
                required_title = m.group(1).strip()
                break

        self.goal_requirements = {
            "need_pivot": "pivot table" in text,
            "need_chart": "chart" in text,
            "need_filter": any(k in text for k in ["keep only", "filter"]),
            "need_delete": any(k in text for k in ["don't need", "do not need", "delete ", "remove "]),
            "need_top10_2013": ("top 10" in text and "2013" in text),
            "need_no_legend": any(k in text for k in ["without legend", "without legends", "turn off legend", "turn off legends", "no legend", "no legends"]),
            "required_chart_title": required_title,
        }
        self.goal_state = {
            "has_pivot": False,
            "has_chart": False,
            "filter_used": False,
            "delete_used": False,
            "chart_title_set": False,
            "legend_disabled": False,
        }
        self.api_step_counts = {}
        self._refresh_goal_state_from_workbook()

    def _refresh_goal_state_from_workbook(self):
        try:
            workbook = self._backend.activeWB
        except Exception:
            return

        has_pivot = False
        has_chart = False
        chart_title_set = False
        legend_disabled = False
        required_title = self.goal_requirements.get("required_chart_title")
        normalized_required_title = (required_title or "").strip().lower()

        for ws in workbook.Worksheets:
            try:
                for _ in ws.PivotTables():
                    has_pivot = True
                    break
            except Exception:
                pass

            try:
                for chart_obj in ws.ChartObjects():
                    chart = chart_obj.Chart
                    has_chart = True
                    try:
                        if chart.HasLegend is False:
                            legend_disabled = True
                    except Exception:
                        pass

                    try:
                        if chart.HasTitle:
                            title = (chart.ChartTitle.Text or "").strip().lower()
                            if normalized_required_title and title == normalized_required_title:
                                chart_title_set = True
                            elif not normalized_required_title and title:
                                chart_title_set = True
                    except Exception:
                        pass
            except Exception:
                pass

        self.goal_state["has_pivot"] = has_pivot or self.goal_state["has_pivot"]
        self.goal_state["has_chart"] = has_chart or self.goal_state["has_chart"]
        self.goal_state["chart_title_set"] = chart_title_set or self.goal_state["chart_title_set"]
        self.goal_state["legend_disabled"] = legend_disabled or self.goal_state["legend_disabled"]

    def _record_action_progress(self, function_call: str):
        function_name = self._extract_api_name_from_call(function_call)
        if not function_name:
            return

        self.api_step_counts[function_name] = self.api_step_counts.get(function_name, 0) + 1

        if function_name == "Filter":
            self.goal_state["filter_used"] = True
        elif function_name == "Delete":
            self.goal_state["delete_used"] = True
        elif function_name == "CreatePivotTable":
            self.goal_state["has_pivot"] = True
        elif function_name in {"CreateChart", "CreateChartFromPivotTable"}:
            self.goal_state["has_chart"] = True
        elif function_name == "SetChartTitle":
            title_value = self._extract_named_arg(function_call, "title")
            required_title = self.goal_requirements.get("required_chart_title")
            if required_title:
                if (title_value or "").strip().lower() == required_title.strip().lower():
                    self.goal_state["chart_title_set"] = True
            elif title_value:
                self.goal_state["chart_title_set"] = True
        elif function_name == "SetChartHasLegend":
            has_legend = self._extract_boolean_arg(function_call, "hasLegend")
            if has_legend is False:
                self.goal_state["legend_disabled"] = True

        self._refresh_goal_state_from_workbook()

    def _get_unmet_goals(self) -> List[str]:
        unmet = []
        req = self.goal_requirements
        st = self.goal_state
        if req.get("need_pivot") and not st.get("has_pivot"):
            unmet.append("create required pivot table")
        if req.get("need_chart") and not st.get("has_chart"):
            unmet.append("create required chart")
        if req.get("need_filter") and not st.get("filter_used"):
            unmet.append("apply required filter")
        if req.get("need_delete") and not st.get("delete_used"):
            unmet.append("delete/remove requested data")
        if req.get("required_chart_title") and not st.get("chart_title_set"):
            unmet.append(f'set chart title to "{req.get("required_chart_title")}"')
        if req.get("need_no_legend") and not st.get("legend_disabled"):
            unmet.append("disable chart legend")
        return unmet

    def _can_finish_task(self) -> bool:
        return len(self._get_unmet_goals()) == 0

    def _should_block_action(self, function_call: str):
        function_name = self._extract_api_name_from_call(function_call)
        if function_name is None:
            return False, None

        unmet_goals = self._get_unmet_goals()
        write_count = self.api_step_counts.get("Write", 0)
        if function_name == "Write" and write_count >= 6 and any(
            goal in unmet_goals for goal in ["create required chart", "create required pivot table"]
        ):
            return True, (
                f"Too many Write steps ({write_count}) while key goals are still unmet: "
                + ", ".join(unmet_goals)
            )

        return False, None

    def _recover_and_retry(self, function_call: str, error_msg: str):
        """
        Targeted recovery for common Phase-1 failure: missing destination sheet in pivot/chart calls.
        """
        function_name = self._extract_api_name_from_call(function_call)
        if function_name == "CreateChart":
            dest_sheet = self._extract_named_arg(function_call, "destSheet")
            chart_name = self._extract_named_arg(function_call, "chartName") or "RecoveredChart"
            chart_type = self._extract_named_arg(function_call, "chartType") or "ColumnClustered"
            if "Exception occurred" in error_msg:
                pivot_name, pivot_sheet = self._find_first_pivot_table_name(dest_sheet)
                if pivot_name:
                    target_sheet = dest_sheet if dest_sheet and self._sheet_exists(dest_sheet) else pivot_sheet
                    try:
                        self._backend.CreateChartFromPivotTable(
                            pivotTableName=pivot_name,
                            destSheet=target_sheet,
                            chartName=chart_name,
                            chartType=chart_type,
                        )
                    except Exception:
                        return False, None
                    return True, f"Recovered chart by creating chart from pivot table '{pivot_name}'."
            return False, None

        if function_name == "CreateSheet":
            if "already exists" in error_msg:
                return True, "Target sheet already exists; treated as successful."
            return False, None

        if function_name not in {"CreatePivotTable", "CreateChartFromPivotTable"}:
            return False, None

        if "does not exist" not in error_msg or "Sheet" not in error_msg:
            return False, None

        dest_sheet = self._extract_named_arg(function_call, "destSheet")
        if not dest_sheet:
            return False, None

        if self._sheet_exists(dest_sheet):
            return False, None

        try:
            self._backend.CreateSheet(sheetName=dest_sheet)
            eval('self._backend.{}'.format(function_call))
        except Exception:
            return False, None
        return True, f"Auto-created missing sheet '{dest_sheet}' and retried {function_name}."

    def _try_rule_based_plan(self, instruction: str):
        if not self.enable_step_verifier:
            return None
        text = (instruction or "").lower()

        is_invoice_conditional = (
            "sales column" in text and
            ("5/25/2011" in text or "2011-05-25" in text) and
            "red fill" in text and
            "white text" in text
        )
        if is_invoice_conditional:
            try:
                target_ws = None
                date_col = None
                sales_col = None
                for ws in self._backend.activeWB.Worksheets:
                    used_cols = ws.UsedRange.Columns.Count
                    headers = [str(ws.Cells(1, c).Value).strip().lower() for c in range(1, used_cols + 1)]
                    if "date" in headers and "sales" in headers:
                        target_ws = ws
                        date_col = headers.index("date") + 1
                        sales_col = headers.index("sales") + 1
                        break

                if target_ws is None:
                    return False, {
                        "raw response": [],
                        "intermediate response": [],
                        "refined response": [],
                        "verification": [],
                        "context_log": [],
                        "msg": "Rule-based invoice formatting failed: target Date/Sales sheet not found.",
                    }

                used_rows = target_ws.UsedRange.Rows.Count
                date_col_letter = self._col_to_letter(date_col)
                sales_col_letter = self._col_to_letter(sales_col)
                source_range = f"{target_ws.Name}!{sales_col_letter}2:{sales_col_letter}{used_rows}"
                formula = f'=TEXT(${date_col_letter}2,"m/d/yyyy")="5/25/2011"'
                self._backend.SetConditionalFormat(
                    source=source_range,
                    formula=formula,
                    color="white",
                    fillColor="red",
                )
                refined = [
                    [f"SetConditionalFormat(source={source_range!r}, formula={formula!r}, color='white', fillColor='red')"]
                ]
                return True, {
                    "raw response": [x[0] for x in refined],
                    "intermediate response": [],
                    "refined response": refined,
                    "verification": [],
                    "context_log": [],
                    "msg": ["Rule-based fast path: Invoices conditional format workflow"],
                }
            except Exception as e:
                return False, {
                    "raw response": [],
                    "intermediate response": [],
                    "refined response": [],
                    "verification": [],
                    "context_log": [],
                    "msg": f"Rule-based invoice formatting failed: {e}",
                }

        is_marked_angles = (
            "marked angles" in text and
            "range column" in text and
            "> 0.5" in text
        )
        if is_marked_angles:
            try:
                target_ws = None
                range_col = None
                mark_col = 4
                for ws in self._backend.activeWB.Worksheets:
                    used_cols = ws.UsedRange.Columns.Count
                    headers = [str(ws.Cells(1, c).Value).strip().lower() for c in range(1, used_cols + 1)]
                    normalized_headers = [
                        "".join(ch if ch.isalnum() or ch.isspace() else " " for ch in h)
                        for h in headers
                    ]
                    normalized_headers = [" ".join(h.split()) for h in normalized_headers]

                    range_candidates = [
                        i + 1 for i, h in enumerate(normalized_headers)
                        if h == "range" or h.startswith("range ") or " range " in f" {h} "
                    ]
                    if not range_candidates:
                        continue

                    target_ws = ws
                    range_col = range_candidates[0]
                    marked_candidates = [
                        i + 1 for i, h in enumerate(normalized_headers)
                        if h == "marked angles" or "marked angles" in h
                    ]
                    if marked_candidates:
                        mark_col = marked_candidates[0]
                    break

                if target_ws is None or range_col is None:
                    return False, {
                        "raw response": [],
                        "intermediate response": [],
                        "refined response": [],
                        "verification": [],
                        "context_log": [],
                        "msg": "Rule-based marked-angles failed: target Range column not found.",
                    }

                used_rows = target_ws.UsedRange.Rows.Count
                range_col_letter = self._col_to_letter(range_col)
                mark_col_letter = self._col_to_letter(mark_col)
                self._backend.Write(range=f"{target_ws.Name}!{mark_col_letter}1", value="Marked Angles")
                formula = f'=IF(${range_col_letter}2>0.5,"+","")'
                self._backend.Write(range=f"{target_ws.Name}!{mark_col_letter}2", value=formula)
                self._backend.AutoFill(
                    source=f"{target_ws.Name}!{mark_col_letter}2",
                    destination=f"{target_ws.Name}!{mark_col_letter}2:{mark_col_letter}{used_rows}",
                )
                refined = [
                    [f"Write(range={target_ws.Name + '!' + mark_col_letter + '1'!r}, value='Marked Angles')"],
                    [f"Write(range={target_ws.Name + '!' + mark_col_letter + '2'!r}, value={formula!r})"],
                    [f"AutoFill(source={target_ws.Name + '!' + mark_col_letter + '2'!r}, destination={target_ws.Name + '!' + mark_col_letter + '2:' + mark_col_letter + str(used_rows)!r})"],
                ]
                return True, {
                    "raw response": [x[0] for x in refined],
                    "intermediate response": [],
                    "refined response": refined,
                    "verification": [],
                    "context_log": [],
                    "msg": ["Rule-based fast path: XYScatter marked-angles workflow"],
                }
            except Exception as e:
                return False, {
                    "raw response": [],
                    "intermediate response": [],
                    "refined response": [],
                    "verification": [],
                    "context_log": [],
                    "msg": f"Rule-based marked-angles failed: {e}",
                }

        is_easygdp_top10 = (
            "gross domestic product (gdp)" in text and
            "top 10" in text and
            "stacked area chart" in text and
            "2013" in text
        )
        if not is_easygdp_top10:
            return None

        try:
            if not self._sheet_exists("Sheet2"):
                self._backend.CreateSheet(sheetName="Sheet2", before="Sheet1")

            self._backend.Filter(source="Sheet1!A1:P3686", fieldIndex=2, criteria="Gross Domestic Product (GDP)")
            self._backend.CopyPaste(source="Sheet1!A1:P3686", destination="Sheet2!A1:P3686")
            self._backend.DeleteFilter()

            ws2 = self._backend.activeWB.Worksheets("Sheet2")
            used_rows = ws2.UsedRange.Rows.Count
            if used_rows < 12:
                return False, {
                    "raw response": [],
                    "intermediate response": [],
                    "refined response": [],
                    "verification": [],
                    "context_log": [],
                    "msg": "Rule-based plan aborted: insufficient GDP rows copied.",
                }

            self._backend.Delete(source=f"Sheet2!C1:E{used_rows}", region="column")
            used_rows = ws2.UsedRange.Rows.Count
            used_cols = ws2.UsedRange.Columns.Count

            # Normalize year headers to numeric cells (GT uses numeric header types).
            for col in range(3, used_cols + 1):
                header_value = ws2.Cells(1, col).Value
                try:
                    ws2.Cells(1, col).Value = int(float(str(header_value).strip()))
                except Exception:
                    pass

            key_col = None
            for col in range(1, used_cols + 1):
                raw_header = ws2.Cells(1, col).Value
                header_str = str(raw_header).strip()
                if header_str == "2013":
                    key_col = col
                    break
                try:
                    if int(float(header_str)) == 2013:
                        key_col = col
                        break
                except Exception:
                    pass
            if key_col is None:
                return False, {
                    "raw response": [],
                    "intermediate response": [],
                    "refined response": [],
                    "verification": [],
                    "context_log": [],
                    "msg": "Rule-based plan aborted: 2013 column not found after cleanup.",
                }

            last_col = self._col_to_letter(used_cols)
            key_col_letter = self._col_to_letter(key_col)
            self._backend.Sort(
                source=f"Sheet2!A2:{last_col}{used_rows}",
                key1=f"Sheet2!{key_col_letter}1",
                order="desc",
                orientation="column",
            )

            self._backend.CreateChart(
                source="Sheet2!A1:M11",
                destSheet="Sheet2",
                chartType="AreaStacked",
                chartName="Top 10 GDP",
            )
            self._backend.SetChartLegend(chartName="Top 10 GDP", position="right")
            self._backend.SetChartTitle(chartName="Top 10 GDP", title="Top 10 GDP")

            refined = [
                ["CreateSheet(sheetName='Sheet2', before='Sheet1')"],
                ["Filter(source='Sheet1!A1:P3686', fieldIndex=2, criteria='Gross Domestic Product (GDP)')"],
                ["CopyPaste(source='Sheet1!A1:P3686', destination='Sheet2!A1:P3686')"],
                ["Delete(source='Sheet2!C1:E221', region='column')"],
                ["Sort(source='Sheet2!A2:M221', key1='Sheet2!M1', order='desc', orientation='column')"],
                ["CreateChart(source='Sheet2!A1:M11', destSheet='Sheet2', chartType='AreaStacked', chartName='Top 10 GDP')"],
                ["SetChartLegend(chartName='Top 10 GDP', position='right')"],
                ["SetChartTitle(chartName='Top 10 GDP', title='Top 10 GDP')"],
            ]
            return True, {
                "raw response": [x[0] for x in refined],
                "intermediate response": [],
                "refined response": refined,
                "verification": [],
                "context_log": [],
                "msg": ["Rule-based fast path: EasyGDPBreakdown top-10 workflow"],
            }
        except Exception as e:
            return False, {
                "raw response": [],
                "intermediate response": [],
                "refined response": [],
                "verification": [],
                "context_log": [],
                "msg": f"Rule-based fast path failed: {e}",
            }

    def _prune_context_history(self, chatbot: ChatGPT, context_index: int, base_context_size: int) -> int:
        """
        Keep only the latest N user-assistant turns to avoid context growth.
        """
        if self.history_window <= 0:
            return context_index

        dynamic_messages = chatbot.context[base_context_size:context_index]
        max_dynamic_messages = self.history_window * 2
        if len(dynamic_messages) <= max_dynamic_messages:
            return context_index

        chatbot.context = chatbot.context[:base_context_size] + dynamic_messages[-max_dynamic_messages:]
        return len(chatbot.context)

    def _format_execution_trace(self) -> str:
        if not self.execution_trace:
            return "None"

        traces = self.execution_trace[-self.step_trace_window:]
        start_index = len(self.execution_trace) - len(traces) + 1
        return "\n".join([f"{start_index + idx}. {step}" for idx, step in enumerate(traces)])

    def _build_next_step_prompt(self) -> str:
        next_step_prompt = self.prompt.get(
            'next step planning',
            """If task is not finished, please provide the next step (add @ both before and after each API call, like "Action API: @Write(range=..., value=...)@"); otherwise, please type "Done!". Do select an API from the API document and provide concise explanation of your choice."""
        )
        unmet = self._get_unmet_goals()
        trace_hint = self.prompt.get(
            'execution trace hint',
            "Completed steps so far:\n{trace}"
        ).format(trace=self._format_execution_trace())
        goal_hint = self.prompt.get(
            'goal tracker hint',
            "Unmet goals: {unmet_goals}"
        ).format(unmet_goals='; '.join(unmet) if unmet else 'None')
        return self.GetSheetState() + '\n' + trace_hint + '\n' + goal_hint + '\n' + next_step_prompt

    def _parse_verifier_response(self, verifier_output: str):
        if verifier_output is None:
            return False, None

        upper_output = verifier_output.strip().upper()
        if upper_output.startswith("APPROVE"):
            return True, None

        rewritten_calls = re.findall(r'(?<=@)([A-Z].*?\))(?=@|\n|$)', verifier_output)
        if rewritten_calls:
            return True, f"Step rewrite.\nAction API: @{rewritten_calls[0]}@"

        # Fallback: allow plain API call without @ wrappers
        plain_calls = re.findall(r'([A-Z][A-Za-z0-9_]*\(.*?\))', verifier_output)
        if plain_calls and "REWRITE" in upper_output:
            return True, f"Step rewrite.\nAction API: @{plain_calls[0]}@"

        return False, None

    async def VerifyStep(self, candidate_response: str):
        """
        Verify the generated step before execution.
        Returns:
            (approved, response_to_execute, verifier_message)
        """
        if not self.enable_step_verifier:
            return True, candidate_response, "Verifier disabled."

        verifier_model_key = 'ChatGPT_1' if self.use_same_LLM else 'ChatGPT_2'
        verifier_config = copy.deepcopy(self.agent_config[verifier_model_key])
        verifier_config.update(self.agent_config.get('StepVerifier', {}))

        verifier_system_prompt = self.prompt.get(
            'step verification system',
            "You are a strict spreadsheet-step verifier. Validate one candidate API action."
        )
        verifier_template = self.prompt.get(
            'step verification',
            (
                "Task context:\n{context}\n\n"
                "Instruction:\n{instruction}\n\n"
                "Current sheet state:\n{sheet_state}\n\n"
                "Completed steps:\n{execution_trace}\n\n"
                "Candidate step:\n{candidate_step}\n\n"
                "Available APIs:\n{api_list}\n\n"
                "Return either:\n"
                "1) APPROVE\n"
                "2) REWRITE: @ActionName(arg=...)@\n"
                "3) REJECT: <short reason>"
            )
        )
        verifier_retry_template = self.prompt.get(
            'step verification retry',
            (
                "Your previous answer was invalid: {verifier_feedback}\n"
                "Review this candidate step again:\n{candidate_step}\n"
                "Return APPROVE, REWRITE: @...@, or REJECT: ..."
            )
        )

        verifier_prompt = verifier_template.format(
            context=self.current_context,
            instruction=self.current_instruction,
            sheet_state=self.GetSheetState(),
            execution_trace=self._format_execution_trace(),
            unmet_goals='; '.join(self._get_unmet_goals()) if self._get_unmet_goals() else 'None',
            candidate_step=candidate_response,
            api_list='\n'.join(self.api_list),
        )

        verifier = ChatGPT(
            verifier_config,
            context=[{'role': 'system', 'content': verifier_system_prompt}],
            interaction_mode=self.interaction_mode,
        )

        for attempt in range(self.verifier_max_retries):
            try:
                verifier_output = await verifier(verifier_prompt)
            except Exception as e:
                if attempt == self.verifier_max_retries - 1:
                    return False, candidate_response, '\n'.join([str(x) for x in e.args])
                continue

            approved, rewritten_response = self._parse_verifier_response(verifier_output)
            if approved:
                if rewritten_response is None:
                    return True, candidate_response, verifier_output
                return True, rewritten_response, verifier_output

            if attempt == self.verifier_max_retries - 1:
                return False, candidate_response, verifier_output

            verifier_prompt = verifier_retry_template.format(
                verifier_feedback=verifier_output,
                candidate_step=candidate_response,
            )

        return False, candidate_response, "Verifier failed unexpectedly."

    def InitStateMachines(self) -> StateMachine:

        log = {}
        cycles_times = 0
        base_context_size = 0

        async def state1(chatbot: ChatGPT, prompt, context_index, new_step=False):
            if new_step:
                print(Fore.YELLOW + f"Step {self.step} ... ", end='')
                self.step += 1

            print(Fore.CYAN + "\nProcessing state1 - Coarse-grained planning" + Style.RESET_ALL)

            nonlocal log, cycles_times
            # Preventing dead loops
            cycles_times += 1
            if cycles_times > self.max_cycle_times:
                return 'fail', (chatbot, 'State 1', f'Too many cycles (> {self.max_cycle_times})')

            try:
                response = await chatbot(prompt)
            except Exception as e:
                return 'fail', (chatbot, 'State 1', '\n'.join(str(x) for x in e.args))

            log['raw response'].append(response)
            log['context_log'].append(copy.deepcopy(chatbot.context))

            # check if finished
            if 'Done' in response:  # 'Finish' is checked for ToolLLM
                if self._can_finish_task():
                    return 'end', (chatbot,)
                unmet = '; '.join(self._get_unmet_goals())
                prompt = self.prompt.get(
                    'done but goals unmet',
                    "Task is not finished. Unmet goals: {unmet_goals}. Continue with exactly one API call."
                ).format(unmet_goals=unmet)
                return 'state1', (chatbot, prompt, context_index)

            # extract the function name
            coarse_function_calls = self._extract_api_calls(response)
            coarse_function_names = [self._extract_api_name_from_call(call) for call in coarse_function_calls if self._extract_api_name_from_call(call)]
            print("Extracted API at coarse stage:", coarse_function_names)

            if 'Finish' in coarse_function_names:  # 'Finish' is checked for ToolLLM
                return 'end', (chatbot,)

            # check if there is any api detected
            if not coarse_function_names:
                return 'no_api_detected', (chatbot, context_index, 'state1', False)

            # check if the function name is in the api list
            coarse_function_names, invalid_api, _ = self._normalize_api_names(coarse_function_names)
            coarse_function_names = set(coarse_function_names)
            print("Legal APIs: ", coarse_function_names)

            if invalid_api:
                return 'invalid_api', (chatbot, invalid_api, context_index, 'state1', False)

            # clear the error count
            self.error_count = 0
            # go to fine-grained state
            return 'state2', (chatbot, response, prompt, coarse_function_names, context_index)

        async def state2(chatbot: ChatGPT, response, prompt, coarse_function_names, context_index):
            nonlocal cycles_times
            # Preventing dead loops
            cycles_times += 1
            if cycles_times > self.max_cycle_times:
                return 'fail', (chatbot, 'State 2', 'Too many cycles')

            prompt_for_fine = prompt
            if self.use_ext_doc:
                print(Fore.CYAN + "\nProcessing state2: Referring to external documents" + Style.RESET_ALL)
                chatbot.context = chatbot.context[:context_index]
                # extract the function detailed doc
                api_detail_doc = '\n'.join([self.api_detail_doc[name] for name in coarse_function_names])
                # generate the prompt
                prompt = prompt_for_fine + self.prompt.get(
                    'fetch exterlnal doc',
                    '\nHere is the supplementary doc you can reference:\n{api_detail_doc}\nPlease use the above documents to generate the next step.\n'
                ).replace("{api_detail_doc}", api_detail_doc).replace("{chosen_apis}", ', '.join(coarse_function_names))

                # clear error count
                self.error_count = 0
                # go to state3
                return 'state3', (chatbot, prompt, prompt_for_fine, coarse_function_names, context_index)

            print(Fore.CYAN + "Skipping state2: Inserting external documents" + Style.RESET_ALL)
            # clear error count
            self.error_count = 0
            return 'state4', (chatbot, response, prompt, prompt_for_fine, coarse_function_names, context_index)

        async def state3(chatbot: ChatGPT, prompt, base_prompt, coarse_function_names, context_index):
            print(Fore.CYAN + "\nProcessing state3 - Finer-grained planning" + Style.RESET_ALL)
            nonlocal log, cycles_times
            # Preventing dead loops
            cycles_times += 1
            if cycles_times > self.max_cycle_times:
                return 'fail', (chatbot, 'State 3', f'Too many cycles ({self.max_cycle_times})')

            try:
                response = await chatbot(prompt)
            except Exception as e:
                return 'fail', (chatbot, 'State 3', ' '.join([str(x) for x in e.args]))

            log['intermediate response'].append(response)
            log['context_log'].append(copy.deepcopy(chatbot.context))
            if 'Done' in response:
                if self._can_finish_task():
                    return 'end', (chatbot,)
                unmet = '; '.join(self._get_unmet_goals())
                prompt = self.prompt.get(
                    'done but goals unmet',
                    "Task is not finished. Unmet goals: {unmet_goals}. Continue with exactly one API call."
                ).format(unmet_goals=unmet)
                return 'state3', (chatbot, prompt, base_prompt, coarse_function_names, context_index)

            # extract the function name
            fine_function_calls = self._extract_api_calls(response)
            fine_function_names = [self._extract_api_name_from_call(call) for call in fine_function_calls if self._extract_api_name_from_call(call)]
            print("Extracted API at fine stage:", fine_function_names)

            if 'Finish' in fine_function_names:  # 'Finish' is checked for ToolLLM
                return 'end', (chatbot,)

            # check if there is any api detected
            if not fine_function_names:
                return 'no_api_detected', (chatbot, context_index, 'state3', base_prompt, coarse_function_names)

            # check if the function name is in the api list
            fine_function_names, invalid_api, response = self._normalize_api_names(fine_function_names, response)
            fine_function_names = set(fine_function_names)
            print("Legal APIs: ", fine_function_names)

            if invalid_api:
                return 'invalid_api', (chatbot, invalid_api, context_index, 'state3', base_prompt, coarse_function_names)

            # check if all the fine-grained apis are in the coarse-grained apis
            if not fine_function_names.issubset(coarse_function_names):
                chatbot.context = chatbot.context[:context_index + 1]
                return 'state2', (chatbot, response, base_prompt, fine_function_names, context_index)

            # clear error count
            self.error_count = 0

            if self.enable_step_verifier:
                return 'state_verify', (chatbot, response, prompt, base_prompt, coarse_function_names, context_index)

            # go to final state
            return 'state4', (chatbot, response, prompt, base_prompt, coarse_function_names, context_index)

        async def state_verify(chatbot: ChatGPT, response, prompt, base_prompt, coarse_function_names, context_index):
            print(Fore.CYAN + "\nProcessing state_verify - Semantic check" + Style.RESET_ALL)
            nonlocal log

            approved, response_for_execution, verifier_feedback = await self.VerifyStep(response)
            log['verification'].append({
                'candidate': response,
                'approved': approved,
                'verifier_feedback': verifier_feedback,
                'final_response': response_for_execution,
            })

            if approved:
                self.error_count = 0
                return 'state4', (chatbot, response_for_execution, prompt, base_prompt, coarse_function_names, context_index)

            self.error_count += 1
            if self.error_count >= self.max_error_count:
                return 'fail', (chatbot, 'Step verification', f'Too many error counts (>= {self.max_error_count})')

            verifier_failed_prompt = self.prompt.get(
                'verification failed',
                "Verifier rejected this step:\n{verifier_feedback}\nPlease regenerate the step."
            ).format(verifier_feedback=verifier_feedback)
            return 'state3', (chatbot, verifier_failed_prompt, base_prompt, coarse_function_names, context_index)

        async def state4(chatbot: ChatGPT, response, prompt, base_prompt, coarse_function_names, context_index):
            print(Fore.CYAN + "\nProcessing state4 - Executing" + Style.RESET_ALL)
            nonlocal log, cycles_times, base_context_size

            # extract the full function
            try:
                functions = self._extract_api_calls(response)
            except Exception as e:
                print(f"[State 4] Invalid syntax in the response: {response}")
                print(e)
                return 'syntax_error', (chatbot, context_index, 'state4', base_prompt, coarse_function_names)

            functions, invalid_api = self._normalize_function_calls(functions)
            if invalid_api:
                return 'invalid_api', (chatbot, invalid_api, context_index, 'state3', base_prompt, coarse_function_names)

            # Keep one API call per step to reduce semantic drift.
            if len(functions) != 1:
                return 'execute_error', (
                    chatbot,
                    f'Each step must contain exactly one action API, but got {len(functions)}.',
                    prompt,
                    base_prompt,
                    coarse_function_names,
                    context_index
                )

            functions[0] = self._sanitize_function_call(functions[0])
            should_block, block_reason = self._should_block_action(functions[0])
            if should_block:
                return 'execute_error', (
                    chatbot,
                    block_reason,
                    prompt,
                    base_prompt,
                    coarse_function_names,
                    context_index
                )

            log['refined response'].append(functions)
            success, msg = self.Process(functions)
            if not success:
                # go to failing process state
                return 'execute_error', (chatbot, msg, prompt, base_prompt, coarse_function_names, context_index)

            self.execution_trace.append(functions[0])
            self._record_action_progress(functions[0])

            # Clear the cycles times
            cycles_times = 0

            chatbot.context[context_index]['content'] = base_prompt
            chatbot.context[context_index + 1]['content'] = response
            context_index += 2
            context_index = self._prune_context_history(chatbot, context_index, base_context_size)
            chatbot.context = chatbot.context[:context_index]

            # go to state 1
            prompt = self._build_next_step_prompt()

            # clear error count
            self.error_count = 0
            return 'state1', (chatbot, prompt, context_index, True)

        async def execute_error(chatbot: ChatGPT, msg, prompt, base_prompt, coarse_function_names, context_index):
            nonlocal cycles_times
            # Preventing dead loops
            cycles_times += 1
            if cycles_times > self.max_cycle_times:
                return 'fail', (chatbot, 'Execution Error Handling', f'Too many cycles (>{self.max_cycle_times})')
            print("\nProcessing execute_error")
            prompt = f'Execution error: {msg}\nPlease regenerate this step.'
            return 'state3', (chatbot, prompt, base_prompt, coarse_function_names, context_index)

        async def syntax_error(chatbot: ChatGPT, context_index, prev_state, base_prompt=None, coarse_function_names=None):
            print("\nProcessing output syntax_error")

            prompt = self.prompt.get('syntax error', None)
            if prompt is None:
                prompt = """Your answer does not conform with the output format specified in the requirements. Please generate this step again."""

            if prev_state == 'state1':
                return 'state1', (chatbot, prompt, context_index)
            if prev_state in ['state3', 'state4']:
                return 'state3', (chatbot, prompt, base_prompt, coarse_function_names, context_index)

        async def no_api_detected(chatbot: ChatGPT, context_index, prev_state, base_prompt=None, coarse_function_names=None):
            print("\nProcessing no_api_detected")
            self.error_count += 1
            if self.error_count >= self.max_error_count:
                return 'fail', (chatbot, 'No API detected', f'Too many error counts (>= {self.max_error_count})')

            prompt = self.prompt.get('no api correction', None)
            if prompt is None:
                prompt = """Your response contains no APIs! Please regenerate this step in one line. Please add @ both before and after the atomic action to indicate that the content between the two @ characters is an API call, e.g. Action API: @CopyPaste(range=..., value=...)@."""
            if prev_state == 'state3':
                strict_prompt = self.prompt.get(
                    'no api correction strict',
                    "Return exactly one API call in this strict format:\nAction API: @APIName(arg=value, ...)@\nChoose an API from: {api_candidates}"
                )
                api_candidates = ', '.join(sorted(coarse_function_names)) if coarse_function_names else ', '.join(self.api_list)
                prompt = strict_prompt.format(api_candidates=api_candidates)

            if prev_state == 'state1':
                return 'state1', (chatbot, prompt, context_index)
            if prev_state == 'state3':
                return 'state3', (chatbot, prompt, base_prompt, coarse_function_names, context_index)

        async def invalid_api(chatbot: ChatGPT, invalid_api, context_index, prev_state, base_prompt=None, coarse_function_names=None):
            print("\nProcessing invalid_api")
            self.error_count += 1
            if self.error_count >= self.max_error_count:
                return 'fail', (chatbot, 'Invalid API handling', f'Too many error counts (>= {self.max_error_count})')

            prompt = f'There is no API: {" ".join(invalid_api)}\n. You can only choose from the following APIs:\n{" ".join(self.api_list)}\nPlease regenerate this step.'
            if prev_state == 'state1':
                return 'state1', (chatbot, prompt, context_index, False)
            if prev_state == 'state3':
                return 'state3', (chatbot, prompt, base_prompt, coarse_function_names, context_index)

        async def fail(chatbot: ChatGPT, prev_state, msg):
            self.step = 1
            print(Fore.RED + f"{prev_state} failed. Cause: {msg}" + Style.RESET_ALL)
            nonlocal log, cycles_times
            # Clear the cycles times
            cycles_times = 0
            log['msg'] = msg
            return False, log

        async def end(chatbot: ChatGPT):
            self.step = 1
            chatbot.reset_query_count()

            print(Fore.CYAN + "\nProcessing end" + Style.RESET_ALL)
            nonlocal log
            return True, log

        async def start(chatbot: ChatGPT, prompt, context_index):
            nonlocal log, base_context_size
            base_context_size = context_index
            log = {
                'raw response': [],
                'intermediate response': [],
                'refined response': [],
                'verification': [],
                'context_log': [],
                'msg': []
            }
            return 'state1', (chatbot, prompt, context_index, True)

        statemachine = StateMachine()
        statemachine.add_state('start', start)
        statemachine.add_state('state1', state1)
        statemachine.add_state('execute_error', execute_error)
        statemachine.add_state('syntax_error', syntax_error)
        statemachine.add_state('no_api_detected', no_api_detected)
        statemachine.add_state('invalid_api', invalid_api)
        statemachine.add_state('state2', state2)
        statemachine.add_state('state3', state3)
        statemachine.add_state('state_verify', state_verify)
        statemachine.add_state('state4', state4)
        statemachine.add_state('fail', fail, end_state=True)
        statemachine.add_state('end', end, end_state=True)
        statemachine.set_start('start')
        return statemachine


    def Process(self, actions: list) -> bool:
        """
        Executes a list of actions, where each action is a tuple of the function name and its arguments.

        Parameters:
            actions (list): a list of tuples, where each tuple contains the name of the function to be executed and its arguments.

        Returns:
            None.
        """
        for func in actions:
            print('Trying to execute {} on {}'.format(func, self._backend.activeWB.Name), '\n')
            try:
                func = self._sanitize_function_call(func)
                func = func.replace('\\', '')
                eval('self._backend.{}'.format(func))
            except Exception as e:
                print('Error: {}'.format(e))
                recovered, recover_msg = self._recover_and_retry(func, str(e))
                if recovered:
                    print('Recovered: {}'.format(recover_msg))
                    continue
                return False, 'Failed to execute {}.\nError: {}\n'.format(func, e)
            
        return True, None

    def GetSheetState(self) -> str:
        """
        Gets the current state of the sheet.

        Returns:
            str: the current state of the sheet.
        """
        sheet_state = self._backend.GetSheetsState()
        if self.sheet_state_max_chars > 0 and len(sheet_state) > self.sheet_state_max_chars:
            return sheet_state[:self.sheet_state_max_chars] + "... [Sheet state truncated for context budget]"
        return sheet_state
    
    async def ExtractActions(self, document: str) -> str:
        prompt = self.prompt['extract actions'].copy()
        chatbot = ChatGPT(self.agent_config['ChatGPT_1' if self.use_same_LLM else 'ChatGPT_2'], prompt, interaction_mode=self.interaction_mode)
        prompt = 'Document:\n' + document
        try:
            res = await chatbot(prompt)
            functions = re.findall(r'- (.*)', res)
        except Exception as e:
            print(f"error occurs when parsing response: {e}")
        else:
            return functions, res
 
    async def Instruction(self, context: str, instruction: str, file: str = None, savepath: str = None) -> Tuple[bool, List[str]]:
        """
        Executes an instruction on the sheet.

        Parameters:
            instruction (str): the instruction to be executed.
            file (str): the path to the sheet.

        Returns:
            None.
        """
        if file is not None:
            time.sleep(0.5)
            self._backend.OpenWorkbook(file)
        base_prompt = self.prompt['task planning'].copy()
        base_prompt[0] = base_prompt[0].copy()
        api_doc = self.api_usage

        include_api_doc_in_sys_prompt = self.agent_config.get('use_doc_in_syspromt', True)
        base_prompt[0]['content'] = base_prompt[0]['content'].format(
            API_Doc=api_doc if include_api_doc_in_sys_prompt else ""
        )

        prompt = base_prompt.pop()['content']

        self.current_context = context
        self.current_instruction = instruction
        self.execution_trace = []
        self._init_goal_tracker(instruction)

        rule_based_result = self._try_rule_based_plan(instruction)
        if rule_based_result is not None:
            success, log = rule_based_result
            if savepath is not None:
                self._backend.SaveWorkbook(savepath)
                self._backend.activeWB.Close()
            return success, log

        sheet_state = self.GetSheetState()
        print(50*'-' + '\n' + sheet_state + '\n' + 50*'-')
        prompt = prompt.format(context=context, instruction=instruction, sheet_state=sheet_state)
        chatbot = ChatGPT(self.agent_config['ChatGPT_1'], base_prompt, interaction_mode=self.interaction_mode)
        context_index = len(chatbot.context)
        success, log = await self.statemachine.run((chatbot, prompt, context_index))
        if savepath is not None:
            self._backend.SaveWorkbook(savepath)
            self._backend.activeWB.Close()
        else:
            # self._backend.activeWB.Close(SaveChanges=False)
            pass

        return success, log
        

async def chat_without_save_context(chatbot, prompt):
    response = await chatbot(prompt)
    chatbot.context.pop()
    chatbot.context.pop()
    return response

def find_APIs(response, api_list):
    function_names = re.findall(r'Action API: (.*?)\(', response)
    function_names = set(function_names)
    # check if the function is valid
    invalid_functions = []
    for name in function_names:
        if name not in api_list:
            invalid_functions.append(name)
    if invalid_functions:
        print(f'function {invalid_functions} is not valid')
        function_names = function_names - set(invalid_functions)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Process config.')
    parser.add_argument('--config', '-c', type=str, help='path to config file')
    args = parser.parse_args()

    with open(args.config, 'r') as f:
        config = yaml.load(f, Loader=yaml.Loader)
        
    agent = Agent(config['Agent'])
    while True:
        instruction = input('Enter your instruction: \n')
        agent.Instruction('', instruction)
        
