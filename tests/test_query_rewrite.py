# -*- coding: utf-8 -*-
import unittest

from agent.query_rewrite import rewrite_query_with_history
from agent.rag_backend import _mobile_query_variants, is_out_of_domain_query


class TestQueryRewrite(unittest.TestCase):
    def test_supports_xiaomi_redmi_models_and_error_code(self):
        item = {"conversation": [
            {"role": "user", "content": "我买的是小米 15 Pro，出现 E001。"},
            {"role": "assistant", "content": "请先重启 WiFi。"},
        ]}
        out = rewrite_query_with_history("它还是连不上怎么办？", item)
        self.assertIn("小米 15 Pro", out)
        self.assertIn("E001", out)
        self.assertIn("WiFi", out)

    def test_supports_redmi_note_and_turbo_models(self):
        item = {"conversation": [{"role": "user", "content": "我在看 Redmi K80 Pro 和 Redmi Note 14。"}]}
        out = rewrite_query_with_history("刚才那款拍照怎么样？", item)
        self.assertIn("Redmi K80 Pro", out)
        self.assertIn("Redmi Note 14", out)

    def test_does_not_add_history_without_reference(self):
        item = {"conversation": [{"role": "user", "content": "小米 15 Pro"}]}
        self.assertEqual(rewrite_query_with_history("电池怎么保养？", item), "电池怎么保养？")

    def test_ood_medical_and_programming_but_keep_mobile_boundaries(self):
        self.assertTrue(is_out_of_domain_query("帮我诊断一下发烧该吃什么药"))
        self.assertTrue(is_out_of_domain_query("帮我写一个 Python 爬虫"))
        self.assertFalse(is_out_of_domain_query("小米手机上的股票软件怎么闪退"))
        self.assertFalse(is_out_of_domain_query("小米手机安装 Python 应用后打不开"))

    def test_mobile_variants_cover_generalization_phrasing(self):
        cases = {
            "家里的无线网怎么都连不上手机。": "WiFi",
            "现在买红米有啥便宜能薅？": "优惠",
            "晚上放着不用也掉电很快怎么办": "掉电",
            "在国外还能用这张卡上网吗": "海外",
            "股票软件怎么闪退": "闪退",
        }
        for query, expected in cases.items():
            variants = _mobile_query_variants(query)
            self.assertTrue(any(expected in value for value in variants), (query, variants))


if __name__ == "__main__":
    unittest.main()
