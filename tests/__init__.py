# -*- coding: utf-8 -*-
"""tests 包标记。

作用：让本目录成为常规包（regular package），避免被用户 site-packages 下
可能存在的第三方 `tests` 包以命名空间包解析规则遮蔽（常规包优先于命名空间
包）。加了本文件后，`python -m unittest tests.test_xxx` 在本机可直接使用。

集群第一波（2026-11-11 优化回路契约）lead 登记。
"""
