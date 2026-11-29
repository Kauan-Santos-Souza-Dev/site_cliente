"""Testes de "só Pix ou WhatsApp" (decisões 110 a 113): botão do WhatsApp, reserva
estendida, ação "marcar como pago", fim do parcelamento e textos legais.

O Mercado Pago é SEMPRE simulado (mock): nenhum teste faz chamada de rede.
"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from contas import legal
from contas.test_utils import login_admin, make_customer, make_order, make_variant
from loja.models import Product, StoreSettings
from pagamentos.models import Payment

from .models import Order
from .whatsapp import build_finish_message

S = Order.Status


def make_waiting_order(user, **fields):
    """Pedido aguardando pagamento: 1 peça de R$ 150 + frete de R$ 19,90, reserva de 30 min."""
    variant = make_variant(slug=f'zap-{Order.objects.count()}', price='150.00', stock=3)
    defaults = {'shipping_cost': Decimal('19.90'), 'expires_at': timezone.now() + timedelta(minutes=30)}
    defaults.update(fields)
    return make_order(user=user, variant=variant, **defaults)


class FinishMessageTest(TestCase):
    """A mensagem pronta do WhatsApp: nº, itens e total, sem dado pessoal."""

    def test_mensagem_tem_numero_itens_e_total(self):
        order = make_waiting_order(make_customer())
        message = build_finish_message(order)
        self.assertIn(f'pedido nº {order.pk}', message)
        self.assertIn('Produto zap-0 (M) x1', message)
        self.assertIn('R$ 150,00', message)  # subtotal do item
        self.assertIn('Total: R$ 169,90', message)  # itens + frete

    def test_mensagem_nao_leva_nome_telefone_nem_endereco(self):
        order = make_waiting_order(make_customer(), customer_name='Maria Secreta', phone='11999998888')
        message = build_finish_message(order)
        for private in (order.customer_name, order.phone, order.street, order.cep, order.user.email):
            self.assertNotIn(private, message)


class FinishByWhatsappTest(TestCase):
    """POST "Finalizar pelo WhatsApp": estende a reserva UMA vez e redireciona ao wa.me."""

    def setUp(self):
        self.customer = make_customer()
        self.client.force_login(self.customer)
        self.order = make_waiting_order(self.customer)
        self.url = reverse('finish_by_whatsapp', args=[self.order.pk])

    def test_detalhe_mostra_os_dois_botoes(self):
        with override_settings(MERCADOPAGO_ACCESS_TOKEN='TEST-token-falso'):
            response = self.client.get(reverse('order_detail', args=[self.order.pk]))
        self.assertContains(response, 'Pagar com Pix')
        self.assertContains(response, 'Finalizar pelo WhatsApp')
        self.assertContains(response, self.url)

    def test_botao_nao_aparece_em_pedido_pago(self):
        self.order.status = S.PAID
        self.order.save()
        response = self.client.get(reverse('order_detail', args=[self.order.pk]))
        self.assertNotContains(response, 'Finalizar pelo WhatsApp')

    def test_redireciona_ao_wa_me_com_a_mensagem_do_pedido(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        parsed = urlparse(response['Location'])
        self.assertEqual(f'{parsed.scheme}://{parsed.netloc}{parsed.path}', f'https://wa.me/{settings.WHATSAPP_NUMBER}')
        text = parse_qs(parsed.query)['text'][0]
        self.assertIn(f'pedido nº {self.order.pk}', text)
        self.assertIn('Total: R$ 169,90', text)

    def test_estende_a_reserva_para_12_horas_por_padrao(self):
        self.client.post(self.url)
        self.order.refresh_from_db()
        self.assertAlmostEqual(
            self.order.expires_at, timezone.now() + timedelta(hours=12), delta=timedelta(seconds=30)
        )
        self.assertIsNotNone(self.order.reservation_extended_at)
        self.assertEqual(self.order.status, S.AWAITING_PAYMENT)  # NÃO vira pago

    def test_prazo_vem_da_configuracao_do_admin(self):
        settings_row = StoreSettings.load()
        settings_row.whatsapp_reservation_minutes = 90
        settings_row.save()
        self.client.post(self.url)
        self.order.refresh_from_db()
        self.assertAlmostEqual(
            self.order.expires_at, timezone.now() + timedelta(minutes=90), delta=timedelta(seconds=30)
        )

    def test_so_estende_uma_vez(self):
        self.client.post(self.url)
        short = timezone.now() + timedelta(minutes=5)
        Order.objects.filter(pk=self.order.pk).update(expires_at=short)
        self.client.post(self.url)  # 2º clique: segue para o WhatsApp, mas não estende de novo
        self.order.refresh_from_db()
        self.assertEqual(self.order.expires_at, short)

    def test_nunca_encurta_uma_reserva_maior(self):
        settings_row = StoreSettings.load()
        settings_row.whatsapp_reservation_minutes = 30
        settings_row.save()
        longer = timezone.now() + timedelta(hours=3)
        Order.objects.filter(pk=self.order.pk).update(expires_at=longer)
        self.client.post(self.url)
        self.order.refresh_from_db()
        self.assertEqual(self.order.expires_at, longer)

    def test_pedido_vencido_nao_e_ressuscitado(self):
        Order.objects.filter(pk=self.order.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        response = self.client.post(self.url)
        self.assertRedirects(response, reverse('order_detail', args=[self.order.pk]))
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, S.EXPIRED)
        self.assertIsNone(self.order.reservation_extended_at)

    def test_so_aceita_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_exige_login(self):
        self.client.logout()
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response['Location'])

    def test_pedido_de_outra_conta_da_404_e_nao_estende(self):
        other = make_customer(email='outra@example.com')
        self.client.force_login(other)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.reservation_extended_at)

    def test_configuracao_recusa_prazo_fora_da_faixa(self):
        for bad in (29, 48 * 60 + 1):
            fresh = StoreSettings.load()
            fresh.whatsapp_reservation_minutes = bad
            with self.assertRaises(ValidationError, msg=str(bad)):
                fresh.full_clean()
        StoreSettings.load().full_clean()  # o padrão (720) é válido


class MarkPaidManuallyTest(TestCase):
    """Ação do admin "Marcar como pago (acerto pelo WhatsApp)" (decisão 111)."""

    def setUp(self):
        admin_user = get_user_model().objects.create_superuser(email='dona@example.com', password='senha-teste-123')
        login_admin(self.client, admin_user)
        self.customer = make_customer()
        self.order = make_waiting_order(self.customer)
        self.url = reverse('admin:pedidos_order_changelist')

    def first_step(self, *orders):
        """1ª tela: escolher a ação mostra o formulário da observação, sem mudar nada."""
        return self.client.post(self.url, {
            'action': 'mark_paid_manually', 'index': 0,
            '_selected_action': [order.pk for order in orders],
        })

    def apply(self, note, *orders):
        """2ª tela: confirma com a observação."""
        return self.client.post(self.url, {
            'action': 'mark_paid_manually', 'apply': '1', 'note': note,
            '_selected_action': [order.pk for order in orders],
        }, follow=True)

    def test_primeira_tela_pede_a_observacao_e_nao_muda_nada(self):
        response = self.first_step(self.order)
        self.assertContains(response, 'Observação (obrigatória)')
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, S.AWAITING_PAYMENT)

    def test_sem_observacao_nao_marca(self):
        for note in ('', '   '):
            response = self.apply(note, self.order)
            self.assertContains(response, 'Observação (obrigatória)')
            self.order.refresh_from_db()
            self.assertEqual(self.order.status, S.AWAITING_PAYMENT)

    def test_com_observacao_marca_pago_e_registra(self):
        self.apply('Pix recebido no WhatsApp, comprovante conferido', self.order)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, S.PAID)
        self.assertEqual(self.order.manual_payment_note, 'Pix recebido no WhatsApp, comprovante conferido')
        log = LogEntry.objects.filter(object_id=str(self.order.pk)).first()
        self.assertIn('comprovante conferido', log.change_message)

    def test_pedido_pago_nao_devolve_estoque_e_pode_ser_enviado(self):
        """O pedido pago manualmente segue o fluxo normal (transições respeitadas)."""
        self.apply('Pago no WhatsApp', self.order)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.stock_restored_at)
        self.order.status = S.SHIPPED
        self.order.save()  # pago -> enviado é permitido

    def test_pula_pedido_vencido_e_pedido_que_nao_aguarda(self):
        expired = make_waiting_order(self.customer, expires_at=timezone.now() - timedelta(minutes=1))
        cancelled = make_waiting_order(self.customer, status=S.CANCELLED)
        self.apply('Pago no WhatsApp', expired, cancelled)
        for order, status in ((expired, S.AWAITING_PAYMENT), (cancelled, S.CANCELLED)):
            order.refresh_from_db()
            self.assertEqual(order.status, status)
            self.assertEqual(order.manual_payment_note, '')

    @override_settings(MERCADOPAGO_ACCESS_TOKEN='TEST-token-falso')
    def test_cancela_o_pix_pendente_para_a_cliente_nao_pagar_duas_vezes(self):
        payment = Payment.objects.create(
            order=self.order, method=Payment.Method.PIX, amount=self.order.total,
            status=Payment.Status.PENDING, gateway_order_id='ORD-ZAP',
            pix_code='codigo', expires_at=timezone.now() + timedelta(minutes=20),
        )
        with mock.patch('pagamentos.gateway.cancel_order') as cancel:
            self.apply('Pago no WhatsApp', self.order)
        cancel.assert_called_once_with('ORD-ZAP')
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.CANCELLED)

    def test_observacao_aparece_no_pedido_do_admin_como_somente_leitura(self):
        self.apply('Pago no WhatsApp', self.order)
        response = self.client.get(reverse('admin:pedidos_order_change', args=[self.order.pk]))
        self.assertContains(response, 'Pago no WhatsApp')
        self.assertNotContains(response, 'name="manual_payment_note"')


class NoInstallmentsTest(TestCase):
    """O parcelamento foi removido por completo (decisão 110)."""

    def test_models_nao_tem_mais_campos_de_parcelas(self):
        product_fields = {field.name for field in Product._meta.get_fields()}
        settings_fields = {field.name for field in StoreSettings._meta.get_fields()}
        self.assertNotIn('max_installments', product_fields)
        for name in ('max_installments', 'min_installment_value', 'interest_policy'):
            self.assertNotIn(name, settings_fields)

    def test_paginas_nao_falam_de_parcelas_nem_de_cartao(self):
        variant = make_variant(price='300.00', stock=2)
        customer = make_customer()
        self.client.force_login(customer)
        session = self.client.session
        session['cart'] = {str(variant.pk): 1}
        session.save()
        pages = [
            reverse('product_detail', args=[variant.product.slug]),
            reverse('checkout'),
            reverse('admin:login'),
        ]
        for url in pages[:2]:
            html = self.client.get(url).content.decode().lower()
            for word in ('parcela', 'cartão', '12x', '3x'):
                self.assertNotIn(word, html, f'{word!r} em {url}')

    def test_admin_nao_mostra_parcelamento(self):
        admin_user = get_user_model().objects.create_superuser(email='dona@example.com', password='senha-teste-123')
        login_admin(self.client, admin_user)
        for url in (reverse('admin:loja_storesettings_change', args=[1]), reverse('admin:loja_product_changelist')):
            html = self.client.get(url).content.decode().lower()
            self.assertNotIn('parcela', html)
            self.assertNotIn('installment', html)
        self.assertContains(
            self.client.get(reverse('admin:loja_storesettings_change', args=[1])),
            'Reserva para finalizar pelo WhatsApp',
        )


NOTICE = 'Ao criar uma conta ou finalizar uma compra neste site, você concorda com os'


class LegalTextsTest(TestCase):
    """Textos legais simplificados (decisão 113): aviso, identificação e prazos iguais aos do código."""

    def test_aviso_de_aceite_em_cadastro_checkout_termos_e_politica(self):
        pages = [reverse('signup'), reverse('terms'), reverse('privacy')]
        for url in pages:
            with self.subTest(url=url):
                html = ' '.join(self.client.get(url).content.decode().split())
                self.assertIn(NOTICE, html)
        customer = make_customer()
        self.client.force_login(customer)
        variant = make_variant(stock=2)
        session = self.client.session
        session['cart'] = {str(variant.pk): 1}
        session.save()
        html = ' '.join(self.client.get(reverse('checkout')).content.decode().split())
        self.assertIn(NOTICE, html)

    def test_cadastro_continua_exigindo_o_aceite_versionado(self):
        """A caixa de aceite e o registro (model Consent) continuam existindo."""
        response = self.client.get(reverse('signup'))
        self.assertContains(response, 'name="accept_terms"')

    @override_settings(STORE_LEGAL_NAME='Loja Exemplo', STORE_CNPJ='00.000.000/0001-00',
                       STORE_ADDRESS='Rua Exemplo, 1, Cidade/SP')
    def test_identificacao_do_fornecedor_vem_do_env_nas_duas_paginas(self):
        for name in ('terms', 'privacy'):
            response = self.client.get(reverse(name))
            for text in ('Loja Exemplo', '00.000.000/0001-00', 'Rua Exemplo, 1, Cidade/SP',
                         'elegancia.crist@gmail.com', settings.WHATSAPP_NUMBER):
                self.assertContains(response, text, msg_prefix=name)

    def test_prazos_da_politica_sao_os_do_codigo(self):
        html = ' '.join(self.client.get(reverse('privacy')).content.decode().split())
        self.assertIn(f'{legal.ORDER_RETENTION.days // 365} anos a partir do pedido', html)
        self.assertIn(f'{legal.UNVERIFIED_ACCOUNT_RETENTION.days} dias', html)
        self.assertIn(f'{legal.LOGIN_ATTEMPT_RETENTION.days} dias', html)

    def test_textos_nao_prometem_cartao_nem_parcelamento(self):
        for name in ('terms', 'privacy'):
            html = self.client.get(reverse(name)).content.decode().lower()
            self.assertNotIn('pix e cartão', html)
            self.assertNotIn('pagamento com cartão', html)
        self.assertContains(self.client.get(reverse('terms')), 'Não vendemos parcelado nem no cartão')

    def test_versoes_novas(self):
        self.assertEqual(legal.PRIVACY_POLICY_VERSION, '2026-11-28')
        self.assertEqual(legal.TERMS_VERSION, '2026-11-28')
