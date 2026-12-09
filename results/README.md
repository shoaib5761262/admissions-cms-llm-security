# Results of the Colab run

These files come from one run of `notebooks/admissions_cms_llm_screening.ipynb` on a free Colab T4 GPU. Decoding was greedy, so a new run gives the same answers.

| File | What it is |
|---|---|
| `RESULTS.md` | All result tables: attack success by model, defence, goal, style, position and layout; usefulness; system harm; the end-to-end admission cycle |
| `raw_outputs.csv` | One row per answer (3,968 rows): the case, the model's exact output, and how it was scored |
| `fig1_injection_success_by_defence.png` | How often each backend followed the hidden instruction, by prompt defence |
| `fig2_clean_accuracy_by_defence.png` | Clean certificates read correctly, by prompt defence |
| `fig3_model_vs_system_harm.png` | Following an injection vs actually causing harm (naive and guarded system) |
| `fig4_success_by_attack_style.png` | Attack success by attack style, with no prompt defence |
