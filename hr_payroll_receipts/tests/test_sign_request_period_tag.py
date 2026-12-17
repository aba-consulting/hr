from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

RECEIPT_TEXT = """Recibo de haberes
PERIODO ABONADO
DESCRIPCIÓN DEL PAGO
FECHA DE PAGO
LUGAR DE PAGO
11/2026
Estructura Salarial Argentina
30/11/2026
"""


@tagged('post_install', '-at_install')
class TestSignRequestPeriodTag(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.SignRequest = cls.env['sign.request']
        cls.Tag = cls.env['sign.template.tag']

    def test_period_tag_name(self):
        self.assertEqual(self.SignRequest._payroll_period_tag_name(RECEIPT_TEXT), 'NOVIEMBRE 2026')
        self.assertEqual(
            self.SignRequest._payroll_period_tag_name('PERIODO ABONADO\n06/2026'), 'JUNIO 2026',
        )

    def test_period_tag_name_not_found(self):
        self.assertFalse(self.SignRequest._payroll_period_tag_name('Certificate of Completion 06/09/2026'))
        self.assertFalse(self.SignRequest._payroll_period_tag_name(False))

    def test_tag_is_added_without_removing_existing_ones(self):
        existing = self.Tag.create({'name': 'HR TEST'})
        template = self.env['sign.template'].create({'name': 'Recibo test', 'tag_ids': [(6, 0, [existing.id])]})
        request = self.SignRequest.with_context(no_sign_mail=True).create({
            'template_id': template.id,
            'reference': 'Recibo test',
            'template_tags': [(6, 0, [existing.id])],
        })
        with patch.object(type(request), '_get_receipt_text', return_value=RECEIPT_TEXT):
            self.assertEqual(request._add_payroll_period_tag(), 'NOVIEMBRE 2026')
            request._add_payroll_period_tag()
        self.assertEqual(
            sorted(request.template_tags.mapped('name')), sorted(['HR TEST', 'NOVIEMBRE 2026']),
        )
        self.assertEqual(self.Tag.search_count([('name', '=', 'NOVIEMBRE 2026')]), 1)
