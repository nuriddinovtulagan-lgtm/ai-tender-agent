"""V45.5: transport lots of etender.uzex.uz written in Uzbek Cyrillic are accepted; others are not."""

from main_v2 import detect_logistics, trade_list_payload

ACCEPT = [
    "Юк ташиш хизмати",
    "Юк ташиш",
    "КР Жумасой кареридан Элликкала туманида жойлашган 68 шпор дамбасига тош ташиш ишлари (3)",
    "«BYD Uzbekistan factory» uchun korroziyaga qarshi voskni XXRdan Jizzax EIZga yetkazib berish bo‘yicha "
    "xizmatlarini xarid qilish",
    "Yuk tashish bo‘yicha transport xizmatlarini ko‘rsatish",
    "Навоий йўллардан мунтазам фойдаланиш давлат муассаси томонидан бажарилаётган йўл қурилиш объектларида "
    "(Автосамасвал 25 тн) ёрдамида йўл қурулиш материаллари ташиш хизмати.",
    "Xitoy-Qozog’iston-O’zbekiston yo’nalishi bo’yicha gabarit bo’lmagan va og’ir vaznli yuklarni tashish",
    "Приобретение услуг по перевозке авиатоплива для реактивных двигателей воздушных судов",
    "TURLI XIL YUKLARNI AVTOMOBIL TRANSPORTIDA TASHISH",
]
REJECT = [
    "Avtotransport vositalarida yo‘lovchilarni tashish xizmatlarini ko‘rsatish",
    "Turon Sex Ustyurt obyektlarida ishchi xodimlarni avtobuslarda tashish xizmatlari",
    "Yuk avtomobillari uchun extiyot qismlar harid qilish",
    "Наманган шахар 1-сон техникуми давлат муассасасига алюмин профилдан эшик ва деразаларни етказиб берувчи ташкилотни танлаш",
    "Maxsus kiyim-kechaklarni tayyorlash va yetkazib berish",
    "Yuk avtomobillari va maxsus tehnikalar uchun shinalar harid qilish",
]


def test_cyrillic_uzbek_transport_lots_accepted():
    for title in ACCEPT:
        assert detect_logistics(title, "", "")[0], title


def test_other_lots_rejected():
    for title in REJECT:
        assert not detect_logistics(title, "", "")[0], title


def test_type_in_payload():
    assert trade_list_payload(3, 2) == {"TypeId": 2, "From": 201, "To": 300, "System_Id": 0}
