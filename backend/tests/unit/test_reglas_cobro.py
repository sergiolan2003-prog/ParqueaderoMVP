from contextlib import nullcontext
from datetime import UTC, date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.clock import FixedClock
from app.modules.accesos.application import entry as entry_module
from app.modules.accesos.application import services as accesos_services
from app.modules.accesos.application.entry import RegistrarEntradaUseCase
from app.modules.accesos.application.services import ValidarSalidaVehiculoUseCase
from app.modules.accesos.infrastructure.models import (
    Carril,
    EventoAcceso,
    Sede,
    Vehiculo,
)
from app.modules.cobros.infrastructure.models import Cobro
from app.modules.pagos.application.services import RegistrarPagoEfectivoUseCase
from app.modules.pagos.domain.entities import Pago
from app.modules.pagos.domain.exceptions import ReferenciaPagoEnUsoError
from app.modules.pases.domain.entities import Pase
from app.modules.tarifas.application.services import _validar_regla_nocturna


class FakeQuery:
    def __init__(self, result):
        self._result = result

    def filter(self, *_args, **_kwargs):
        return self

    def order_by(self, *_args, **_kwargs):
        return self

    def first(self):
        return self._result


class FakePagoRepository:
    def __init__(self) -> None:
        self.pagos: list[Pago] = []

    def get_by_reference(self, referencia: str) -> Pago | None:
        for pago in self.pagos:
            if pago.referencia_pasarela == referencia:
                return pago
        return None

    def get_by_charge_id(self, cobro_id: UUID) -> Pago | None:
        for pago in self.pagos:
            if pago.cobro_id == cobro_id:
                return pago
        return None

    def add(self, pago: Pago) -> None:
        self.pagos.append(pago)


class FakePaseRepository:
    def __init__(self) -> None:
        self.pases: list[Pase] = []

    def get_by_charge_id(self, cobro_id: UUID) -> Pase | None:
        for pase in self.pases:
            if pase.cobro_id == cobro_id:
                return pase
        return None

    def add(self, pase: Pase) -> None:
        self.pases.append(pase)


class FakePagoSession:
    def __init__(
        self,
        cobros: dict[UUID, SimpleNamespace],
        sedes: dict[UUID, SimpleNamespace],
    ):
        self._cobros = cobros
        self._sedes = sedes
        self.commits = 0
        self.selected_cobro_id: UUID | None = None

    def scalar(self, _stmt):
        if self.selected_cobro_id is None:
            return None
        return self._cobros.get(self.selected_cobro_id)

    def get(self, model, entity_id):
        if model is Cobro:
            return self._cobros.get(entity_id)
        if model is Sede:
            return self._sedes.get(entity_id)
        return None

    def begin_nested(self):
        return nullcontext()

    def commit(self) -> None:
        self.commits += 1


# ---------------------------------------------------------------------------
# Regla #6: Validacion de tarifas (RN-02) - nocturna >= diurna se rechaza
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("valor_nocturno", [Decimal("6000.00"), Decimal("7500.00")])
def test_rn02_rechaza_tarifa_nocturna_mayor_o_igual_a_diurna(
    valor_nocturno: Decimal,
) -> None:
    tarifa_diurna = SimpleNamespace(valor=Decimal("6000.00"))
    fake_db = MagicMock()
    fake_db.query.return_value = FakeQuery(tarifa_diurna)

    with pytest.raises(HTTPException) as exc_info:
        _validar_regla_nocturna(
            fake_db,
            sede_id=uuid4(),
            tipo_vehiculo="CARRO",
            franja="NOCTURNA",
            valor=valor_nocturno,
            vigente_desde=date(2026, 11, 30),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["codigo"] == "RN_02"


def test_rn02_acepta_tarifa_nocturna_estrictamente_menor_que_diurna() -> None:
    tarifa_diurna = SimpleNamespace(valor=Decimal("6000.00"))
    fake_db = MagicMock()
    fake_db.query.return_value = FakeQuery(tarifa_diurna)

    _validar_regla_nocturna(
        fake_db,
        sede_id=uuid4(),
        tipo_vehiculo="CARRO",
        franja="NOCTURNA",
        valor=Decimal("4000.00"),
        vigente_desde=date(2026, 11, 30),
    )


# ---------------------------------------------------------------------------
# Regla #7: Pago idempotente - confirmar 2 veces misma referencia deja 1 pago
# ---------------------------------------------------------------------------


def test_pago_efectivo_idempotente_deja_un_solo_pago_con_misma_referencia() -> None:
    sede_id = uuid4()
    cobro_id = uuid4()
    sede = SimpleNamespace(
        id=sede_id,
        inicio_dia_operativo=time(6, 0),
        zona_horaria="America/Bogota",
    )
    cobro = SimpleNamespace(
        id=cobro_id,
        placa="ABC123",
        sede_id=sede_id,
        valor=Decimal("6000.00"),
        estado="PENDIENTE",
    )
    fake_db = FakePagoSession({cobro_id: cobro}, {sede_id: sede})
    fake_db.selected_cobro_id = cobro_id
    clock = FixedClock(datetime(2026, 11, 30, 15, 0, tzinfo=UTC))

    use_case = RegistrarPagoEfectivoUseCase(fake_db, clock=clock)
    fake_pagos = FakePagoRepository()
    fake_pases = FakePaseRepository()
    use_case._pagos = fake_pagos
    use_case._pases = fake_pases

    primero = use_case.ejecutar(cobro_id=cobro_id, referencia_pago="REF-IDEMP01")
    segundo = use_case.ejecutar(cobro_id=cobro_id, referencia_pago="REF-IDEMP01")

    assert primero.repetido is False
    assert segundo.repetido is True
    assert primero.pago_id == segundo.pago_id
    assert primero.pase_id == segundo.pase_id
    assert len(fake_pagos.pagos) == 1
    assert len(fake_pases.pases) == 1
    assert cobro.estado == "PAGADO"


def test_pago_efectivo_rechaza_reutilizar_referencia_en_otro_cobro() -> None:
    sede_id = uuid4()
    cobro_id_1 = uuid4()
    cobro_id_2 = uuid4()
    fake_db = FakePagoSession({}, {sede_id: SimpleNamespace(id=sede_id)})
    use_case = RegistrarPagoEfectivoUseCase(fake_db)
    fake_pagos = FakePagoRepository()
    fake_pagos.add(
        Pago(
            id=uuid4(),
            cobro_id=cobro_id_1,
            medio="EFECTIVO",
            valor=Decimal("6000.00"),
            referencia_pasarela="REF-DUP01",
            pagado_en=datetime(2026, 11, 30, 15, 0, tzinfo=UTC),
        )
    )
    use_case._pagos = fake_pagos
    use_case._pases = FakePaseRepository()

    with pytest.raises(ReferenciaPagoEnUsoError):
        use_case.ejecutar(cobro_id=cobro_id_2, referencia_pago="REF-DUP01")


# ---------------------------------------------------------------------------
# Regla #5: Un cobro por dia (RN-03 y RN-04) - reingreso con pase vigente
# ---------------------------------------------------------------------------


def test_reingreso_con_pase_vigente_no_genera_cobro_nuevo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sede_id = uuid4()
    carril_id = uuid4()
    evento_id = uuid4()
    sede = SimpleNamespace(
        id=sede_id,
        inicio_dia_operativo=time(6, 0),
        zona_horaria="America/Bogota",
        cupos_carro=50,
        cupos_moto=20,
    )
    carril = SimpleNamespace(id=carril_id, sede_id=sede_id, sentido="ENTRADA")
    vehiculo = SimpleNamespace(placa="ABC123", tipo="CARRO")

    class FakeEntrySession:
        def __init__(self) -> None:
            self.query_calls = 0
            self.commits = 0

        def query(self, *_args):
            self.query_calls += 1
            if self.query_calls == 1:
                return FakeQuery(None)  # EventoAcceso duplicado -> no existe
            if self.query_calls == 2:
                return FakeQuery((uuid4(),))  # Pase vigente -> existe
            return FakeQuery(None)  # Cobro existente -> None

        def get(self, model, entity_id):
            if model is Carril and entity_id == carril_id:
                return carril
            if model is Sede and entity_id == sede_id:
                return sede
            if model is Vehiculo and entity_id == "ABC123":
                return vehiculo
            return None

        def begin_nested(self):
            return nullcontext()

        def execute(self, _stmt):
            result = MagicMock()
            result.scalar_one_or_none.return_value = evento_id
            return result

        def commit(self) -> None:
            self.commits += 1

    monkeypatch.setattr(
        entry_module,
        "contar_vehiculos_dentro_por_tipo",
        lambda *_args, **_kwargs: 1,
    )
    monkeypatch.setattr(
        entry_module,
        "vehiculo_en_parqueadero",
        lambda *_args, **_kwargs: False,
    )
    motor_spy = MagicMock()
    monkeypatch.setattr(entry_module, "MotorCobro", motor_spy)

    clock = FixedClock(datetime(2026, 11, 30, 20, 0, tzinfo=UTC))
    use_case = RegistrarEntradaUseCase(FakeEntrySession(), clock=clock)

    resultado = use_case.ejecutar(
        evento_id=evento_id,
        placa="ABC123",
        carril_id=carril_id,
        confianza_lpr=0.98,
    )

    assert resultado.pase_vigente is True
    assert resultado.cobro_creado is False
    assert resultado.cobro_id is None
    motor_spy.assert_not_called()


# ---------------------------------------------------------------------------
# Regla #8: Salida (RN-06) - moto sin cobro, carro pagado y carro pendiente
# ---------------------------------------------------------------------------


def _build_exit_session(
    *,
    carril,
    sede,
    vehiculo,
    cobro_pendiente=None,
    cobro_dia=None,
):
    class FakeExitSession:
        def __init__(self) -> None:
            self.added: list[object] = []
            self.commits = 0
            self._cobro_calls = 0

        def query(self, model):
            if model is Carril:
                return FakeQuery(carril)
            if model is Sede:
                return FakeQuery(sede)
            if model is Vehiculo:
                return FakeQuery(vehiculo)
            if model is Cobro:
                self._cobro_calls += 1
                if self._cobro_calls == 1:
                    return FakeQuery(cobro_pendiente)
                return FakeQuery(cobro_dia)
            return FakeQuery(None)

        def add(self, obj) -> None:
            self.added.append(obj)

        def commit(self) -> None:
            self.commits += 1

    return FakeExitSession()


def test_salida_moto_sin_cobro_autoriza_apertura_de_barrera(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sede_id = uuid4()
    carril_id = uuid4()
    sede = SimpleNamespace(
        id=sede_id,
        inicio_dia_operativo=time(6, 0),
        zona_horaria="America/Bogota",
    )
    carril = SimpleNamespace(id=carril_id, sede_id=sede_id, sentido="SALIDA")
    moto = SimpleNamespace(placa="XYZ12A", tipo="MOTO")
    fake_db = _build_exit_session(carril=carril, sede=sede, vehiculo=moto)

    monkeypatch.setattr(
        accesos_services,
        "listar_vehiculos_dentro_de_sede",
        lambda *_args, **_kwargs: [
            {
                "placa": "XYZ12A",
                "ultima_entrada": datetime(2026, 11, 30, 14, 0, tzinfo=UTC),
            }
        ],
    )

    clock = FixedClock(datetime(2026, 11, 30, 16, 0, tzinfo=UTC))
    resultado = ValidarSalidaVehiculoUseCase(fake_db, clock=clock).ejecutar(
        placa="XYZ12A",
        carril_id=carril_id,
    )

    assert resultado["barrera_abre"] is True
    assert resultado["cobro_id"] is None
    assert resultado["valor"] == Decimal("0.00")
    assert len(fake_db.added) == 1
    assert isinstance(fake_db.added[0], EventoAcceso)


def test_salida_carro_con_cobro_pendiente_bloquea_barrera(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sede_id = uuid4()
    carril_id = uuid4()
    cobro_id = uuid4()
    sede = SimpleNamespace(
        id=sede_id,
        inicio_dia_operativo=time(6, 0),
        zona_horaria="America/Bogota",
    )
    carril = SimpleNamespace(id=carril_id, sede_id=sede_id, sentido="SALIDA")
    carro = SimpleNamespace(placa="ABC123", tipo="CARRO")
    cobro_pendiente = SimpleNamespace(
        id=cobro_id,
        placa="ABC123",
        sede_id=sede_id,
        dia_operativo=date(2026, 11, 30),
        valor=Decimal("6000.00"),
        estado="PENDIENTE",
        codigo_referencia="REF-PEND01",
    )
    fake_db = _build_exit_session(
        carril=carril,
        sede=sede,
        vehiculo=carro,
        cobro_pendiente=cobro_pendiente,
    )

    monkeypatch.setattr(
        accesos_services,
        "listar_vehiculos_dentro_de_sede",
        lambda *_args, **_kwargs: [
            {
                "placa": "ABC123",
                "ultima_entrada": datetime(2026, 11, 30, 14, 0, tzinfo=UTC),
            }
        ],
    )

    clock = FixedClock(datetime(2026, 11, 30, 16, 0, tzinfo=UTC))
    resultado = ValidarSalidaVehiculoUseCase(fake_db, clock=clock).ejecutar(
        placa="ABC123",
        carril_id=carril_id,
    )

    assert resultado["barrera_abre"] is False
    assert resultado["cobro_id"] == cobro_id
    assert "deuda pendiente" in str(resultado["motivo"]).lower()
    assert len(fake_db.added) == 0


def test_salida_carro_con_cobro_pagado_y_pase_vigente_abre_barrera(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sede_id = uuid4()
    carril_id = uuid4()
    cobro_id = uuid4()
    instante = datetime(2026, 11, 30, 16, 0, tzinfo=UTC)
    sede = SimpleNamespace(
        id=sede_id,
        inicio_dia_operativo=time(6, 0),
        zona_horaria="America/Bogota",
    )
    carril = SimpleNamespace(id=carril_id, sede_id=sede_id, sentido="SALIDA")
    carro = SimpleNamespace(placa="ABC123", tipo="CARRO")
    cobro_pagado = SimpleNamespace(
        id=cobro_id,
        placa="ABC123",
        sede_id=sede_id,
        dia_operativo=date(2026, 11, 30),
        valor=Decimal("6000.00"),
        estado="PAGADO",
        codigo_referencia="REF-PAGO01",
    )
    fake_db = _build_exit_session(
        carril=carril,
        sede=sede,
        vehiculo=carro,
        cobro_pendiente=None,
        cobro_dia=cobro_pagado,
    )

    monkeypatch.setattr(
        accesos_services,
        "listar_vehiculos_dentro_de_sede",
        lambda *_args, **_kwargs: [
            {
                "placa": "ABC123",
                "ultima_entrada": datetime(2026, 11, 30, 14, 0, tzinfo=UTC),
            }
        ],
    )
    fake_pase = Pase(
        id=uuid4(),
        cobro_id=cobro_id,
        placa="ABC123",
        sede_id=sede_id,
        dia_operativo=date(2026, 11, 30),
        vigente_desde=datetime(2026, 11, 30, 14, 5, tzinfo=UTC),
        vigente_hasta=datetime(2026, 12, 1, 11, 0, tzinfo=UTC),
    )
    fake_pase_repo = MagicMock()
    fake_pase_repo.get_by_charge_id.return_value = fake_pase
    monkeypatch.setattr(
        accesos_services,
        "SqlAlchemyPaseRepository",
        lambda _db: fake_pase_repo,
    )

    clock = FixedClock(instante)
    resultado = ValidarSalidaVehiculoUseCase(fake_db, clock=clock).ejecutar(
        placa="ABC123",
        carril_id=carril_id,
    )

    assert resultado["barrera_abre"] is True
    assert resultado["cobro_id"] == cobro_id
    assert len(fake_db.added) == 1

def test_reingreso_sin_pase_reutiliza_cobro_existente_del_dia_operativo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sede_id = uuid4()
    carril_id = uuid4()
    evento_id = uuid4()
    cobro_id = uuid4()
    tarifa_id = uuid4()
    sede = SimpleNamespace(
        id=sede_id,
        inicio_dia_operativo=time(6, 0),
        zona_horaria="America/Bogota",
        cupos_carro=50,
        cupos_moto=20,
    )
    carril = SimpleNamespace(id=carril_id, sede_id=sede_id, sentido="ENTRADA")
    vehiculo = SimpleNamespace(placa="ABC123", tipo="CARRO")
    cobro_existente = SimpleNamespace(
        id=cobro_id,
        tarifa_id=tarifa_id,
        valor=Decimal("6000.00"),
        codigo_referencia="REF-EXIST01",
        entrada_en=datetime(2026, 11, 30, 14, 0, tzinfo=UTC),
    )

    class FakeEntryReuseSession:
        def __init__(self) -> None:
            self.query_calls = 0
            self.commits = 0

        def query(self, *_args):
            self.query_calls += 1
            if self.query_calls == 1:
                return FakeQuery(None)  # EventoAcceso duplicado -> no existe
            if self.query_calls == 2:
                return FakeQuery(None)  # Pase vigente -> no existe
            return FakeQuery(cobro_existente)  # Cobro del dia -> existe

        def get(self, model, entity_id):
            if model is Carril and entity_id == carril_id:
                return carril
            if model is Sede and entity_id == sede_id:
                return sede
            if model is Vehiculo and entity_id == "ABC123":
                return vehiculo
            return None

        def begin_nested(self):
            return nullcontext()

        def execute(self, _stmt):
            result = MagicMock()
            result.scalar_one_or_none.return_value = evento_id
            return result

        def commit(self) -> None:
            self.commits += 1

    monkeypatch.setattr(
        entry_module,
        "contar_vehiculos_dentro_por_tipo",
        lambda *_args, **_kwargs: 1,
    )
    monkeypatch.setattr(
        entry_module,
        "vehiculo_en_parqueadero",
        lambda *_args, **_kwargs: False,
    )
    motor_spy = MagicMock()
    monkeypatch.setattr(entry_module, "MotorCobro", motor_spy)

    clock = FixedClock(datetime(2026, 11, 30, 20, 0, tzinfo=UTC))
    use_case = RegistrarEntradaUseCase(FakeEntryReuseSession(), clock=clock)

    resultado = use_case.ejecutar(
        evento_id=evento_id,
        placa="ABC123",
        carril_id=carril_id,
        confianza_lpr=0.98,
    )

    assert resultado.pase_vigente is False
    assert resultado.cobro_creado is False
    assert resultado.cobro_id == cobro_id
    assert resultado.codigo_referencia == "REF-EXIST01"
    motor_spy.assert_not_called()