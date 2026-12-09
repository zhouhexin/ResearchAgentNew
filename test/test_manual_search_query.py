import pytest

from agent.search_query import SearchQueryError, prepare_query, years_from_description


@pytest.mark.parametrize(('text', 'years'), [
    ('找 2023 年以来的论文', (2023, None)),
    ('找 2023 年后的单目深度论文', (2024, None)),
    ('找 2023年前的单目深度论文', (None, 2022)),
    ('找 2023 年后端优化论文', (2023, 2023)),
    ('2020 年至 2023 年视觉 Transformer 论文', (2020, 2023)),
    ('近三年的语义分割研究', (2024, 2026)),
    ('2024 年发表的单目深度估计研究', (2024, 2024)),
    ('深度估计方法', (None, None)),
])
def test_description_years(text, years):
    assert years_from_description(text, 2026) == years


@pytest.mark.parametrize('text', ['1900 年前的论文', '2100 年后的论文'])
def test_exclusive_year_outside_search_range(text):
    with pytest.raises(SearchQueryError, match='超出可检索范围'):
        years_from_description(text, 2026)


def test_query_validation_preserves_venue_phrases_and_rejects_malformed_output():
    class Model:
        terms = ['vision transformer', 'monocular depth estimation']

        def with_structured_output(self, *args, **kwargs):
            return self

        def invoke(self, messages):
            return {'terms': self.terms}

    model = Model()
    result = prepare_query(model, '找单目深度论文', 'venues', 2026, method='json_schema')
    assert result == {'query': 'vision transformer monocular depth estimation', 'start_year': None, 'end_year': None}
    model.terms = ['单目深度估计']
    with pytest.raises(SearchQueryError):
        prepare_query(model, '找单目深度论文', 'venues', 2026, method='json_schema')
    with pytest.raises(SearchQueryError, match='起始年份'):
        prepare_query(model, '2025 年至 2020 年', 'arxiv', 2026, method='json_schema')
