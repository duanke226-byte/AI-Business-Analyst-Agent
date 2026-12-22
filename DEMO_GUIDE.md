# Reproduce the synthetic demo

1. Run `python tests/golden_workbook.py Golden.xlsx` in the project environment.
2. Start with `python -m streamlit run app.py`. Create a conversation, upload Golden.xlsx, select Raw_Data and Summary, and confirm the headers.
3. In the business audit panel select the workbook, Raw_Data as detail, Summary as comparison, CPM as metric, and Reported CPM as the reported column. Filter comparison Channel to Total; select the overall grain. Confirm Spend / IMP and the applicable currency scope when prompted.
4. Run the audit. The synthetic reference is 16 computed versus 15 reported, a 6.25% relative discrepancy.
5. For a scripted offline demonstration of joining workbooks and CSV, chart rendering and conversation-history isolation, run `python scripts/run_offline_tests.py tests/test_demo_delivery.py -q`.

All inputs here are synthetic. The budget CSV is in `demo/channel_targets.csv`. The generated workbook is ignored by Git.
