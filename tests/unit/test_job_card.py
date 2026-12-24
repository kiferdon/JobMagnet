import unittest

from job_watcher.domain.job_card import extract_job_card


class JobCardTests(unittest.TestCase):
    def test_standalone_welcome_to_brand_extracts_exact_company_span(self):
        text = "Staff Backend Software Engineer - Remote (Portugal)\nWELCOME TO OLX"
        card = extract_job_card(text)
        self.assertEqual(
            card["role"]["value"], "Staff Backend Software Engineer - Remote (Portugal)"
        )
        self.assertEqual(
            card["company"],
            {"value": "OLX", "start": text.index("OLX"), "end": len(text)},
        )

    def test_generic_welcome_to_intro_is_not_a_company(self):
        text = "Staff Backend Software Engineer - Remote (Portugal)\nWelcome to our team"
        card = extract_job_card(text)
        self.assertIsNotNone(card["role"])
        self.assertIsNone(card["company"])

    def test_verified_hirify_identity_header_survives_original_seo_title_variant(self):
        text = (
            "Role: Senior Engine Developer (C++)\nCompany: ExampleCo\n"
            "Work arrangement: remote\n\nHirify description:\n"
            "Senior Engine Developer / C++ City · Работа в ExampleCo\n"
            "Build synthetic games."
        )
        card = extract_job_card(text, trusted_hirify_header=True)
        self.assertEqual(card["role"]["value"], "Senior Engine Developer (C++)")
        self.assertEqual(card["company"]["value"], "ExampleCo")
        self.assertEqual([option["value"] for option in card["work_arrangements"]], ["remote"])
        self.assertIsNone(extract_job_card(text)["role"])

    def test_trusted_hirify_missing_employer_does_not_infer_it_from_body_title(self):
        text = (
            "Role: Senior Engine Developer (C++)\nWork arrangement: remote\n\n"
            "Hirify description:\nSenior Engine Developer / C++ City · Работа в ExampleCo"
        )
        card = extract_job_card(text, trusted_hirify_header=True)
        self.assertEqual(card["role"]["value"], "Senior Engine Developer (C++)")
        self.assertIsNone(card["company"])

    def test_explicit_remote_position_statement_is_work_evidence(self):
        text = (
            "Technical Lead\nExampleCo\nThis is a fully remote position, "
            "so experience building hybrid systems is useful!"
        )
        card = extract_job_card(text)
        self.assertEqual(card["work_arrangements"], [{"value": "remote", "start": 41, "end": 47}])
        evidence = card["work_arrangements"][0]
        self.assertEqual(text[evidence["start"] : evidence["end"]], "remote")

    def test_negated_remote_position_statement_does_not_offer_remote(self):
        self.assertEqual(
            extract_job_card("This is not a remote position.")["work_arrangements"], []
        )

    def test_oversized_explicit_text_fields_are_omitted_without_truncating_evidence(self):
        from job_watcher.contracts.preview import VacancyPreview

        for label, field in [("Role", "role"), ("Company", "company"), ("Salary", "compensation")]:
            with self.subTest(field=field):
                text = "#jobs\n\n" + label + ": " + "A" * 301
                card = extract_job_card(text)
                self.assertIsNone(card[field])
                VacancyPreview(
                    content_key="https://jobs.example.test/large-field",
                    content_sha256="a" * 64,
                    **card,
                )

    def test_text_field_length_boundary_keeps_the_entire_exact_source_quote(self):
        for label, field in [("Role", "role"), ("Salary", "compensation")]:
            with self.subTest(field=field):
                text = "\n💼 " + label + ": " + "A" * 300
                value = extract_job_card(text)[field]
                self.assertEqual(value["value"], "A" * 300)
                self.assertEqual(text[value["start"] : value["end"]], value["value"])

    def test_identical_original_hirify_title_does_not_clear_trusted_salary(self):
        text = (
            "Role: Senior Unreal Engine 5 Developer\nCompany: ExampleCo\n"
            "Salary: 40000–60000 RUB\n\nHirify description:\n"
            "Senior Unreal Engine 5 Developer\nExampleCo\nBuild reliable games."
        )
        card = extract_job_card(text, trusted_hirify_header=True)
        self.assertEqual(
            card["role"], {"value": "Senior Unreal Engine 5 Developer", "start": 6, "end": 38}
        )
        self.assertEqual(card["company"]["value"], "ExampleCo")
        self.assertEqual(card["compensation"]["value"], "40000–60000 RUB")

    def test_body_prose_naming_the_role_does_not_blank_the_title_card(self):
        text = (
            "Senior C++ Developer (HFT)\nIntella\n"
            "Вакансия Senior C++ Developer (HFT), работа в компании Intella, с релокацией.\n"
            "AI-Native Software Engineer will build game features\nResponsibilities"
        )
        card = extract_job_card(text)
        self.assertEqual(card["role"]["value"], "Senior C++ Developer (HFT)")
        self.assertEqual(card["company"]["value"], "Intella")

    def test_non_engineering_titles_and_inline_prose_are_handled(self):
        card = extract_job_card("Middle 2D Animator\nStepico Games\nAbout Us")
        self.assertEqual(card["role"]["value"], "Middle 2D Animator")
        self.assertEqual(card["company"]["value"], "Stepico Games")
        resume = extract_job_card("Lead 3D Artist в поиске новых проектов")
        self.assertIsNone(resume["company"])

    def test_identical_role_headlines_with_distinct_employers_remain_ambiguous(self):
        text = "Software Engineer\nFirstCo\n\nSoftware Engineer\nSecondCo"
        self.assertEqual(
            extract_job_card(text),
            {
                "role": None,
                "company": None,
                "compensation": None,
                "work_arrangements": [],
            },
        )

    def test_compensation_quote_preserves_missing_currency_period_and_source_offsets(self):
        text = "#jobs\n\n💰 Зарплата: 40 000–60 000 (на руки)\n"
        compensation = extract_job_card(text)["compensation"]
        self.assertEqual(
            compensation,
            {
                "value": "40 000–60 000 (на руки)",
                "start": 19,
                "end": 42,
            },
        )
        self.assertEqual(text[compensation["start"] : compensation["end"]], compensation["value"])

    def test_compensation_requires_a_clear_label(self):
        for text in ["Software Engineer\nExampleCo", "40 000–60 000", "We discuss salary later."]:
            with self.subTest(text=text):
                self.assertIsNone(extract_job_card(text)["compensation"])

    def test_english_compensation_labels_preserve_the_quote(self):
        for label in ["Salary", "Compensation"]:
            with self.subTest(label=label):
                self.assertEqual(
                    extract_job_card(label + ": negotiable")["compensation"]["value"], "negotiable"
                )

    def test_conflicting_compensation_labels_are_not_numerically_normalized(self):
        card = extract_job_card("Salary: 40 000\nCompensation: 40000")
        self.assertIsNone(card["compensation"])

    def test_identical_repeated_compensation_quote_keeps_first_source_span(self):
        self.assertEqual(
            extract_job_card("Salary: 40 000\nSalary: 40 000")["compensation"],
            {"value": "40 000", "start": 8, "end": 14},
        )

    def test_verified_hirify_header_compensation_preserves_currency_despite_body_quote(self):
        text = (
            "Role: Software Engineer\nSalary: 40000–60000 RUB\n\nHirify description:\n"
            "Зарплата: 40 000–60 000 (на руки)"
        )
        self.assertEqual(
            extract_job_card(text, trusted_hirify_header=True)["compensation"],
            {"value": "40000–60000 RUB", "start": 32, "end": 47},
        )

    def test_untrusted_text_marker_cannot_make_competing_salary_authoritative(self):
        text = (
            "Role: Software Engineer\nSalary: 40000–60000 RUB\n\nHirify description:\n"
            "Зарплата: 40 000–60 000 (на руки)"
        )
        self.assertIsNone(extract_job_card(text)["compensation"])

    def test_hirify_origin_without_exact_normalized_header_does_not_prefer_a_salary(self):
        text = "Salary: 100 USD\nSalary: 200 USD"
        self.assertIsNone(extract_job_card(text, trusted_hirify_header=True)["compensation"])

    def test_technical_lead_source_title_with_generic_company_section(self):
        text = "Technical Lead\nExampleCo\nCompany\nWe build reliable tools."
        card = extract_job_card(text)
        self.assertEqual(card["role"], {"value": "Technical Lead", "start": 0, "end": 14})
        self.assertEqual(card["company"], {"value": "ExampleCo", "start": 15, "end": 24})

    def test_company_before_embedded_architect_headline_is_preserved(self):
        text = (
            "#middle #embedded\n\nExampleCo\n"
            "Архитектор программного обеспечения (Embedded)\n"
            "Опыт работы: 3–6 лет\nФормат работы: удалённо или гибрид или офис"
        )
        card = extract_job_card(text)
        self.assertEqual(card["company"], {"value": "ExampleCo", "start": 19, "end": 28})
        self.assertEqual(card["role"]["value"], "Архитектор программного обеспечения (Embedded)")
        self.assertEqual(
            [item["value"] for item in card["work_arrangements"]], ["remote", "hybrid", "on_site"]
        )

    def test_later_engineer_prose_and_bullets_do_not_create_another_job(self):
        text = (
            "Software Engineer\nExampleCo\nResponsibilities\n"
            "Work with a software engineer\n"
            "- Help our software engineer\n"
            "• Senior software engineer mentoring experience\n"
        )
        card = extract_job_card(text)
        self.assertIsNotNone(card["role"])
        self.assertEqual(card["role"]["value"], "Software Engineer")
        self.assertEqual(card["company"]["value"], "ExampleCo")

    def test_source_headline_company_and_offset_survive_tags_and_emoji(self):
        text = "#jobs #python\n\n🚀 Software Architect\nExampleCo\n\nОпыт работы: 5 лет\n"
        card = extract_job_card(text)
        self.assertEqual(card["role"], {"value": "Software Architect", "start": 17, "end": 35})
        self.assertEqual(card["company"], {"value": "ExampleCo", "start": 36, "end": 45})

    def test_bilingual_job_headlines_are_recognized(self):
        for role in ["Staff Backend Engineer", "Senior C++ разработчик", "Software Engineer"]:
            with self.subTest(role=role):
                card = extract_job_card(role + "\nExampleCo\nОписание работы")
                self.assertEqual(card["role"]["value"], role)
                self.assertEqual(card["company"]["value"], "ExampleCo")

    def test_inline_company_uses_exact_source_substrings(self):
        text = "\n💼 Frontend Engineer в ExampleCo\nОпыт работы: 3 года"
        card = extract_job_card(text)
        self.assertEqual(card["role"], {"value": "Frontend Engineer", "start": 3, "end": 20})
        self.assertEqual(card["company"], {"value": "ExampleCo", "start": 23, "end": 32})

    def test_explicit_labels_keep_values_and_evidence(self):
        text = "Role: Platform Engineer\nCompany: ExampleCo\nWork arrangement: hybrid"
        card = extract_job_card(text)
        self.assertEqual(card["role"]["value"], "Platform Engineer")
        self.assertEqual(card["company"]["value"], "ExampleCo")
        self.assertEqual(card["work_arrangements"], [{"value": "hybrid", "start": 61, "end": 67}])

    def test_all_explicitly_offered_work_options_remain_available(self):
        text = "Формат работы: удалённо или гибрид или офис"
        self.assertEqual(
            extract_job_card(text)["work_arrangements"],
            [
                {"value": "remote", "start": 15, "end": 23},
                {"value": "hybrid", "start": 28, "end": 34},
                {"value": "on_site", "start": 39, "end": 43},
            ],
        )

    def test_location_remote_does_not_add_eligibility_claims(self):
        text = "📍Remote (Португалия)"
        self.assertEqual(
            extract_job_card(text),
            {
                "role": None,
                "company": None,
                "compensation": None,
                "work_arrangements": [{"value": "remote", "start": 1, "end": 7}],
            },
        )

    def test_standalone_work_option_after_headline_is_not_a_company(self):
        card = extract_job_card("Software Engineer\nRemote")
        self.assertEqual(card["role"]["value"], "Software Engineer")
        self.assertIsNone(card["company"])
        self.assertEqual(card["work_arrangements"], [{"value": "remote", "start": 18, "end": 24}])

    def test_narrative_work_words_are_not_work_arrangements(self):
        text = "Software Engineer\nExampleCo\nWe built a remote debugger for hybrid systems."
        self.assertEqual(extract_job_card(text)["work_arrangements"], [])

    def test_empty_tags_or_standalone_company_do_not_become_a_role(self):
        for text in ["", " \n\n", "#jobs #remote", "ExampleCo"]:
            with self.subTest(text=text):
                self.assertEqual(
                    extract_job_card(text),
                    {
                        "role": None,
                        "company": None,
                        "compensation": None,
                        "work_arrangements": [],
                    },
                )

    def test_sections_and_unrelated_paragraphs_are_not_companies(self):
        for following in [
            "Опыт работы",
            "График: полный день",
            "Requirements",
            "About us",
            "Задачи",
            "Технологии",
            "Team",
            "What We Offer",
            "Job Description",
            "We build useful tools for software engineers.",
            "https://example.test",
        ]:
            with self.subTest(following=following):
                card = extract_job_card("Software Engineer\n" + following)
                self.assertIsNotNone(card["role"])
                self.assertIsNone(card["company"])

    def test_anonymous_employer_stays_unknown(self):
        for company in ["Anonymous employer", "Confidential", "Компания не указана"]:
            with self.subTest(company=company):
                card = extract_job_card("Role: Software Engineer\nCompany: " + company)
                self.assertIsNone(card["company"])

    def test_multiple_job_sections_do_not_pool_card_fields(self):
        text = (
            "Software Engineer\nExampleCo\nSalary: 40 000\nWork arrangement: remote\n\n"
            "Software Architect\nOtherCo\nSalary: 60 000\nWork arrangement: on-site"
        )
        self.assertEqual(
            extract_job_card(text),
            {
                "role": None,
                "company": None,
                "compensation": None,
                "work_arrangements": [],
            },
        )

    def test_explicit_conflicting_companies_do_not_form_a_single_card(self):
        text = "Role: Software Engineer\nCompany: FirstCo\nCompany: SecondCo"
        self.assertEqual(
            extract_job_card(text),
            {
                "role": None,
                "company": None,
                "compensation": None,
                "work_arrangements": [],
            },
        )

    def test_explicit_company_supports_lowercase_brand_without_guessing_a_url(self):
        card = extract_job_card("Role: Software Engineer\nCompany: example.io")
        self.assertEqual(card["company"]["value"], "example.io")

    def test_an_unrelated_company_label_does_not_turn_website_into_company(self):
        self.assertIsNone(extract_job_card("Company: https://example.test")["company"])

    def test_negated_work_option_is_not_offered(self):
        self.assertEqual(extract_job_card("Формат работы: не удалённо")["work_arrangements"], [])

    def test_all_evidence_slices_original_unmodified_text(self):
        text = (
            "#jobs\r\n\r\n  👩‍💻 Role: Software Engineer  \r\n Company: ExampleCo \r\nФормат: офис"
        )
        card = extract_job_card(text)
        self.assertEqual(card["role"]["value"], "Software Engineer")
        self.assertEqual(card["company"]["value"], "ExampleCo")
        for evidence in [card["role"], card["company"]]:
            self.assertEqual(text[evidence["start"] : evidence["end"]], evidence["value"])
        evidence = card["work_arrangements"][0]
        self.assertEqual(text[evidence["start"] : evidence["end"]], "офис")
