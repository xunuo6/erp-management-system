#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Isolated regression tests for critical ERP flows and the read-only assistant."""
import os
import sys
import unittest
from io import BytesIO
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND_DIR)
os.environ['ERP_DATABASE_URI'] = 'sqlite:///:memory:'

from app import (
    app, db, Product, Supplier, Customer, Inventory, InventoryLog,
    PurchaseOrder, SalesOrder,
)


class ERPFlowTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True)
        with app.app_context():
            db.session.remove()
            db.drop_all()
            db.create_all()
            supplier = Supplier(name='测试供应商')
            customer = Customer(name='测试客户')
            product = Product(
                code='TEST-001', name='测试商品', unit='个',
                purchase_price=10, sale_price=15, safety_stock=5
            )
            db.session.add_all([supplier, customer, product])
            db.session.flush()
            db.session.add(Inventory(product_id=product.id, quantity=3))
            db.session.commit()
            self.supplier_id = supplier.id
            self.customer_id = customer.id
            self.product_id = product.id
        self.client = app.test_client()

    def tearDown(self):
        with app.app_context():
            db.session.remove()

    def inventory_quantity(self):
        with app.app_context():
            return Inventory.query.filter_by(product_id=self.product_id).one().quantity

    def test_rejects_empty_invalid_quantity_and_negative_price(self):
        cases = [
            {'items': []},
            {'items': [{'product_id': self.product_id, 'quantity': 0}]},
            {'items': [{'product_id': self.product_id, 'quantity': -1}]},
            {'items': [{'product_id': self.product_id, 'quantity': 1, 'unit_price': -0.01}]},
            {'items': [{'product_id': 99999, 'quantity': 1}]},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                response = self.client.post('/api/sales-orders', json={
                    'customer_id': self.customer_id, **payload
                })
                self.assertEqual(response.status_code, 400)
        with app.app_context():
            self.assertEqual(SalesOrder.query.count(), 0)

    def test_rejects_missing_supplier_or_customer(self):
        purchase = self.client.post('/api/purchase-orders', json={
            'supplier_id': 99999,
            'items': [{'product_id': self.product_id, 'quantity': 1}],
        })
        sales = self.client.post('/api/sales-orders', json={
            'customer_id': 99999,
            'items': [{'product_id': self.product_id, 'quantity': 1}],
        })
        self.assertEqual(purchase.status_code, 404)
        self.assertEqual(sales.status_code, 404)

    def test_purchase_receive_updates_stock_once(self):
        response = self.client.post('/api/purchase-orders', json={
            'supplier_id': self.supplier_id,
            'items': [{'product_id': self.product_id, 'quantity': 4, 'unit_price': 9.5}],
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        order_id = response.get_json()['id']
        self.assertEqual(self.client.post(f'/api/purchase-orders/{order_id}/approve').status_code, 200)
        self.assertEqual(self.client.post(f'/api/purchase-orders/{order_id}/pay').status_code, 200)
        self.assertEqual(self.client.post(f'/api/purchase-orders/{order_id}/receive').status_code, 200)
        self.assertEqual(self.inventory_quantity(), 7)
        self.assertEqual(self.client.post(f'/api/purchase-orders/{order_id}/receive').status_code, 400)
        self.assertEqual(self.inventory_quantity(), 7)
        with app.app_context():
            self.assertEqual(InventoryLog.query.filter_by(reference_no=response.get_json()['order_no']).count(), 1)

    def test_sales_shipping_rejects_short_stock_without_partial_changes(self):
        response = self.client.post('/api/sales-orders', json={
            'customer_id': self.customer_id,
            'items': [{'product_id': self.product_id, 'quantity': 4}],
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        order_id = response.get_json()['id']
        self.assertEqual(self.client.post(f'/api/sales-orders/{order_id}/confirm').status_code, 200)
        self.assertEqual(self.client.post(f'/api/sales-orders/{order_id}/collect').status_code, 200)
        response = self.client.post(f'/api/sales-orders/{order_id}/ship')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.inventory_quantity(), 3)
        with app.app_context():
            order = db.session.get(SalesOrder, order_id)
            self.assertEqual(order.status, 'collected')
            self.assertEqual(InventoryLog.query.count(), 0)

    def test_supplier_return_reduces_stock_once_after_approval(self):
        response = self.client.post('/api/return-orders', json={
            'supplier_id': self.supplier_id,
            'items': [{'product_id': self.product_id, 'quantity': 1, 'unit_price': 10}],
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        order = response.get_json()
        for action in ('submit', 'approve', 'return'):
            response = self.client.post(f"/api/return-orders/{order['id']}/{action}")
            self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.inventory_quantity(), 2)
        self.assertEqual(self.client.post(f"/api/return-orders/{order['id']}/return").status_code, 400)
        self.assertEqual(self.inventory_quantity(), 2)
        with app.app_context():
            self.assertEqual(InventoryLog.query.filter_by(reference_no=order['order_no']).count(), 1)

    def test_customer_return_increases_stock_once_after_approval(self):
        response = self.client.post('/api/customer-returns', json={
            'customer_id': self.customer_id,
            'items': [{'product_id': self.product_id, 'quantity': 1, 'unit_price': 15}],
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        order = response.get_json()
        for action in ('submit', 'approve', 'receive'):
            response = self.client.post(f"/api/customer-returns/{order['id']}/{action}")
            self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.inventory_quantity(), 4)
        self.assertEqual(self.client.post(f"/api/customer-returns/{order['id']}/receive").status_code, 400)
        self.assertEqual(self.inventory_quantity(), 4)
        with app.app_context():
            self.assertEqual(InventoryLog.query.filter_by(reference_no=f"客户退货入库 CR-{order['order_no']}").count(), 1)

    def test_assistant_calls_read_only_inventory_tool_and_returns_evidence(self):
        with patch.dict(os.environ, {
            'ERP_AI_BASE_URL': '', 'ERP_AI_API_KEY': '', 'ERP_AI_MODEL': '',
        }):
            response = self.client.post('/api/agent/ask', json={'question': '哪些商品需要补货？'})
        self.assertEqual(response.status_code, 200, response.get_json())
        result = response.get_json()
        self.assertTrue(result['read_only'])
        self.assertEqual(result['tool']['name'], 'inventory_alerts')
        self.assertEqual(result['evidence']['items'][0]['suggested_replenishment'], 7)
        self.assertIn('测试商品', result['answer'])
        self.assertEqual(self.inventory_quantity(), 3)

    def test_sales_shipping_decrements_stock_once(self):
        response = self.client.post('/api/sales-orders', json={
            'customer_id': self.customer_id,
            'items': [{'product_id': self.product_id, 'quantity': 2}],
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        order = response.get_json()
        for action in ('confirm', 'collect', 'ship'):
            response = self.client.post(f"/api/sales-orders/{order['id']}/{action}")
            self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(self.inventory_quantity(), 1)
        self.assertEqual(self.client.post(f"/api/sales-orders/{order['id']}/ship").status_code, 400)
        self.assertEqual(self.inventory_quantity(), 1)
        with app.app_context():
            self.assertEqual(InventoryLog.query.filter_by(reference_no=order['order_no']).count(), 1)

    def test_rejects_invalid_purchase_order_without_creating_record(self):
        response = self.client.post('/api/purchase-orders', json={
            'supplier_id': self.supplier_id,
            'items': [{'product_id': self.product_id, 'quantity': 1, 'unit_price': 'NaN'}],
        })
        self.assertEqual(response.status_code, 400)
        with app.app_context():
            self.assertEqual(PurchaseOrder.query.count(), 0)

    def test_profit_reports_keep_cost_snapshot_after_product_price_changes(self):
        response = self.client.post('/api/sales-orders', json={
            'customer_id': self.customer_id,
            'items': [{'product_id': self.product_id, 'quantity': 1}],
        })
        self.assertEqual(response.status_code, 201, response.get_json())
        order = response.get_json()
        for action in ('confirm', 'collect', 'ship'):
            self.assertEqual(self.client.post(f"/api/sales-orders/{order['id']}/{action}").status_code, 200)
        with app.app_context():
            product = db.session.get(Product, self.product_id)
            product.purchase_price = 99
            db.session.commit()
        product_profit = self.client.get('/api/stats/profit-products').get_json()[0]
        order_profit = self.client.get('/api/stats/profit-orders').get_json()[0]
        self.assertEqual(product_profit['cost_amount'], 10)
        self.assertEqual(product_profit['profit_amount'], 5)
        self.assertEqual(order_profit['cost_amount'], 10)
        self.assertEqual(order_profit['profit_amount'], 5)

    def test_existing_dashboard_and_statistics_endpoints_remain_available(self):
        paths = [
            '/api/dashboard', '/api/stats/sales-rank',
            '/api/stats/sales-trend?period=day',
            '/api/stats/profit-products', '/api/stats/profit-orders',
            '/api/reconciliation/customers', '/api/reconciliation/suppliers',
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_assistant_uses_configured_model_with_mocked_transport(self):
        import agent
        model_response = BytesIO(b'{"choices":[{"message":{"content":"model answer"}}]}')
        with patch.dict(os.environ, {
            'ERP_AI_BASE_URL': 'https://ai.example/v1',
            'ERP_AI_API_KEY': 'test-only-key',
            'ERP_AI_MODEL': 'test-model',
        }):
            with patch.object(agent.urllib.request, 'urlopen', return_value=model_response) as urlopen:
                response = self.client.post('/api/agent/ask', json={'question': '哪些商品需要补货？'})
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result['mode'], 'AI模型+本地工具')
        self.assertIn('model answer', result['answer'])
        urlopen.assert_called_once()
        self.assertEqual(urlopen.call_args.kwargs['timeout'], 15)

    def test_assistant_falls_back_when_model_is_unavailable(self):
        import agent
        import urllib.error
        with patch.dict(os.environ, {
            'ERP_AI_BASE_URL': 'https://ai.example/v1',
            'ERP_AI_API_KEY': 'test-only-key',
            'ERP_AI_MODEL': 'test-model',
        }):
            with patch.object(agent.urllib.request, 'urlopen', side_effect=urllib.error.URLError('offline')):
                response = self.client.post('/api/agent/ask', json={'question': '哪些商品需要补货？'})
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result['mode'], '本地工具助手')
        self.assertIn('测试商品', result['answer'])
        self.assertIsNotNone(result['warning'])

    def test_assistant_reports_quota_failure_without_echoing_provider_details(self):
        import agent
        import urllib.error
        response_body = BytesIO('{"error":{"message":"用户额度不足，剩余额度：$0.000000"}}'.encode('utf-8'))
        proxy_error = urllib.error.HTTPError(
            'https://proxy.example/v1/chat/completions', 402, 'Payment Required', {}, response_body
        )
        with patch.dict(os.environ, {
            'ERP_AI_BASE_URL': 'https://proxy.example/v1',
            'ERP_AI_API_KEY': 'test-only-key',
            'ERP_AI_MODEL': 'test-model',
        }):
            with patch.object(agent.urllib.request, 'urlopen', side_effect=proxy_error):
                response = self.client.post('/api/agent/ask', json={'question': '哪些商品需要补货？'})
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result['mode'], '本地工具助手')
        self.assertIn('额度不足', result['warning'])
        self.assertNotIn('$0.000000', result['warning'])
        self.assertIn('测试商品', result['answer'])

    def test_assistant_validates_question_length(self):
        response = self.client.post('/api/agent/ask', json={'question': '查' * 201})
        self.assertEqual(response.status_code, 400)


if __name__ == '__main__':
    unittest.main()
