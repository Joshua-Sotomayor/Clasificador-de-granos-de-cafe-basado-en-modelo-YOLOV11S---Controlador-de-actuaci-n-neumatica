/**
 * @file main.cpp
 * @brief Firmware ESP32 Esclavo para Actuación Mecatrónica Neumática (-PCB1, MOPPI)
 *
 * Gestiona:
 * 1. Control de 4 canales de electroválvulas (-Y1..-Y4) con extensión y rearmado de pulso continuo (millis()).
 * 2. Control proporcional PWM del alimentador vibratorio (-A_AV via filtro RC 10 kOhm / 1 uF + LMV358M, 0 a 5 V) en GPIO 22.
 * 3. Señalización óptica con luces piloto industriales (-H1..-H4, 24V): ROJA (18), VERDE (17), BLANCA (16), AMARILLA (4).
 * 4. Lectura analógica de transductores piezoresistivos de presión (-SP0..-SP3, 0 a 5 bar, 0.5 a 4.5 V) en GPIOs 34, 35, 32, 33.
 * 5. Protocolo serial seguro delimitado por '\n' a 115200 baudios.
 */

#include <Arduino.h>
#include <limits.h>
#include <string.h>

// =====================================================================
// 1. CONFIGURACIÓN DE PINES Y CONSTANTES (-PCB1, TABLA 7 Y TABLA 25)
// =====================================================================

static const uint8_t NUM_CANALES = 4;
static const unsigned long TIEMPO_PULSO_DEFAULT_MS = 20;

// Mapeo de pines GPIO para las 4 electroválvulas neumáticas (-Y1..-Y4)
static const uint8_t PINES_VALVULAS[NUM_CANALES] = {
    25,  // Canal 0 (-Y1)
    26,  // Canal 1 (-Y2)
    27,  // Canal 2 (-Y3)
    14   // Canal 3 (-Y4)
};

// Control PWM del alimentador vibratorio (-A_AV via filtro RC 10 kOhm / 1 uF + LMV358M)
static const uint8_t PIN_CONTROL_BANDA = 22;
static const uint32_t PWM_BANDA_FREQ_HZ = 20000;
static const uint8_t PWM_BANDA_RES_BITS = 8;
#if !(defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3))
static const uint8_t PWM_BANDA_CANAL = 0;
#endif

// Luces piloto de estado industrial (-H1..-H4, 24V vía transistores / drivers)
static const uint8_t PIN_LUZ_ROJA     = 18;
static const uint8_t PIN_LUZ_VERDE    = 17;
static const uint8_t PIN_LUZ_BLANCA   = 16;
static const uint8_t PIN_LUZ_AMARILLA = 4;

// Entradas analógicas ADC1 de sensores piezoresistivos (-SP0..-SP3, 0..5 bar, 0.5..4.5 V)
static const uint8_t PINES_PRESION[NUM_CANALES] = {
    34,  // Canal 0 (-SP0)
    35,  // Canal 1 (-SP1)
    32,  // Canal 2 (-SP2)
    33   // Canal 3 (-SP3)
};

// Divisor resistivo en acondicionamiento de presión (Rsup = 330 Ohm, Rinf = 470 Ohm -> 0.5875)
static const float R_DIV_SUP_OHM = 330.0f;
static const float R_DIV_INF_OHM = 470.0f;
static const float FACTOR_DIVISOR_PRESION = R_DIV_INF_OHM / (R_DIV_SUP_OHM + R_DIV_INF_OHM);

// Umbrales configurables de diagnóstico neumático (coherentes con Tabla 25)
static const float UMBRAL_SENSOR_DESCONECTADO_V = 0.25f;
static const float UMBRAL_PRESION_MIN_BAR = 1.0f;

// =====================================================================
// 2. ESTRUCTURA DE ESTADO DE CANALES Y BUFFER SERIAL
// =====================================================================

struct CanalValvula {
    uint8_t pin;
    bool activo;
    unsigned long tiempoActivacion;
    bool pendienteVerificacionPresion;
};

static CanalValvula canales[NUM_CANALES];

// Buffer para recepción serial no bloqueante con guarda contra desbordamiento
static const size_t BUFFER_SERIAL_LEN = 64;
static char bufferSerial[BUFFER_SERIAL_LEN];
static size_t indiceBuffer = 0;
static bool bufferDesbordado = false;

// =====================================================================
// 3. DECLARACIÓN DE FUNCIONES AUXILIARES
// =====================================================================

bool parsearEnteroEstricto(const char* texto, int& valorSalida, int minVal, int maxVal);
void fijarPwmBanda(uint8_t duty);
void procesarComando(const char* comando);
void desactivarTodosLosCanales();
void dispararCanal(uint8_t canal);
void conmutarPiloto(const char* color);
bool verificarPresionCanal(uint8_t canal);
void leerSerialNoBloqueante();
void actualizarTemporizadores();

// =====================================================================
// 4. SETUP Y LOOP
// =====================================================================

void setup() {
    Serial.begin(115200);
    while (!Serial && millis() < 1000) {
        // Breve espera para estabilización en arranque
    }

    // Configurar pines de electroválvulas como salidas en LOW
    for (uint8_t i = 0; i < NUM_CANALES; i++) {
        canales[i].pin = PINES_VALVULAS[i];
        canales[i].activo = false;
        canales[i].tiempoActivacion = 0;
        canales[i].pendienteVerificacionPresion = false;

        pinMode(canales[i].pin, OUTPUT);
        digitalWrite(canales[i].pin, LOW);
    }

    // Configurar PWM para control proporcional de alimentador vibratorio (-A_AV)
#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
    ledcAttach(PIN_CONTROL_BANDA, PWM_BANDA_FREQ_HZ, PWM_BANDA_RES_BITS);
#else
    ledcSetup(PWM_BANDA_CANAL, PWM_BANDA_FREQ_HZ, PWM_BANDA_RES_BITS);
    ledcAttachPin(PIN_CONTROL_BANDA, PWM_BANDA_CANAL);
#endif
    fijarPwmBanda(0);

    // Configurar luces piloto de señalización (arranque por defecto: BLANCA encendida)
    pinMode(PIN_LUZ_ROJA, OUTPUT);
    digitalWrite(PIN_LUZ_ROJA, LOW);

    pinMode(PIN_LUZ_VERDE, OUTPUT);
    digitalWrite(PIN_LUZ_VERDE, LOW);

    pinMode(PIN_LUZ_BLANCA, OUTPUT);
    digitalWrite(PIN_LUZ_BLANCA, HIGH);

    pinMode(PIN_LUZ_AMARILLA, OUTPUT);
    digitalWrite(PIN_LUZ_AMARILLA, LOW);

    // Configurar entradas analógicas ADC1 de transductores piezoresistivos (-SP0..-SP3)
    analogReadResolution(12);
    analogSetAttenuation(ADC_11db);
    for (uint8_t i = 0; i < NUM_CANALES; i++) {
        pinMode(PINES_PRESION[i], INPUT);
    }

    Serial.println("MOPPI:ESP32_READY");
}

void loop() {
    // 1. Lectura y ensamblado no bloqueante de tramas seriales
    leerSerialNoBloqueante();

    // 2. Control de apagado automático de pulsos de 20 ms y verificación analógica por canal
    actualizarTemporizadores();
}

// =====================================================================
// 5. IMPLEMENTACIÓN DE FUNCIONES
// =====================================================================

bool parsearEnteroEstricto(const char* texto, int& valorSalida, int minVal, int maxVal) {
    if (texto == nullptr || texto[0] == '\0') {
        return false;
    }

    long acumulado = 0;
    for (size_t i = 0; texto[i] != '\0'; i++) {
        char c = texto[i];
        if (c < '0' || c > '9') {
            return false;
        }
        int digito = c - '0';
        if (acumulado > (LONG_MAX - digito) / 10L) {
            return false;
        }
        acumulado = acumulado * 10L + digito;
        if (acumulado > (long)maxVal) {
            return false;
        }
    }

    if (acumulado < (long)minVal || acumulado > (long)maxVal) {
        return false;
    }

    valorSalida = (int)acumulado;
    return true;
}

void fijarPwmBanda(uint8_t duty) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
    ledcWrite(PIN_CONTROL_BANDA, duty);
#else
    ledcWrite(PWM_BANDA_CANAL, duty);
#endif
}

void leerSerialNoBloqueante() {
    while (Serial.available() > 0) {
        char c = (char)Serial.read();

        if (c == '\n' || c == '\r') {
            if (bufferDesbordado) {
                bufferDesbordado = false;
                indiceBuffer = 0;
                Serial.println("ERR:INVALID_CMD");
            } else if (indiceBuffer > 0) {
                bufferSerial[indiceBuffer] = '\0';
                procesarComando(bufferSerial);
                indiceBuffer = 0;
            }
        } else {
            if (bufferDesbordado) {
                // Descartar resto de trama hasta fin de línea
                continue;
            }
            if (indiceBuffer < BUFFER_SERIAL_LEN - 1) {
                bufferSerial[indiceBuffer++] = c;
            } else {
                bufferDesbordado = true;
                indiceBuffer = 0;
            }
        }
    }
}

void procesarComando(const char* comando) {
    // Comando PING -> PONG
    if (strcmp(comando, "PING") == 0) {
        Serial.println("PONG");
        return;
    }

    // Comando STOP -> Apaga válvulas y fija banda PWM en 0
    if (strcmp(comando, "STOP") == 0) {
        desactivarTodosLosCanales();
        fijarPwmBanda(0);
        Serial.println("OK:STOP");
        return;
    }

    // Comando PARO -> Apaga válvulas y fija banda PWM en 0
    if (strcmp(comando, "PARO") == 0) {
        desactivarTodosLosCanales();
        fijarPwmBanda(0);
        Serial.println("OK:PARO");
        return;
    }

    // Control de alimentador vibratorio / banda: BANDA:ON, BANDA:OFF o BANDA:<0..100>
    if (strcmp(comando, "BANDA:ON") == 0) {
        fijarPwmBanda(255);
        Serial.println("OK:BANDA:100");
        return;
    }
    if (strcmp(comando, "BANDA:OFF") == 0) {
        fijarPwmBanda(0);
        Serial.println("OK:BANDA:0");
        return;
    }
    if (strncmp(comando, "BANDA:", 6) == 0) {
        int pct = 0;
        if (parsearEnteroEstricto(comando + 6, pct, 0, 100)) {
            uint8_t duty = (uint8_t)((pct * 255 + 50) / 100);
            fijarPwmBanda(duty);
            Serial.print("OK:BANDA:");
            Serial.println(pct);
        } else {
            Serial.println("ERR:INVALID_CMD");
        }
        return;
    }

    // Señalización de luces piloto: PILOT:<RED|GREEN|WHITE|YELLOW>
    if (strncmp(comando, "PILOT:", 6) == 0) {
        conmutarPiloto(comando + 6);
        return;
    }

    // Comando ACT:<0..3> -> Activa o reengancha el pulso del canal especificado
    if (strncmp(comando, "ACT:", 4) == 0) {
        int canal = 0;
        if (parsearEnteroEstricto(comando + 4, canal, 0, NUM_CANALES - 1)) {
            dispararCanal((uint8_t)canal);
        } else {
            Serial.println("ERR:INVALID_CHANNEL");
        }
        return;
    }

    // Comando desconocido (sin reflejar trama cruda)
    Serial.println("ERR:INVALID_CMD");
}

void conmutarPiloto(const char* color) {
    if (strcmp(color, "RED") == 0) {
        digitalWrite(PIN_LUZ_ROJA, HIGH);
        digitalWrite(PIN_LUZ_VERDE, LOW);
        digitalWrite(PIN_LUZ_BLANCA, LOW);
        digitalWrite(PIN_LUZ_AMARILLA, LOW);
        Serial.println("OK:PILOT:RED");
    } else if (strcmp(color, "GREEN") == 0) {
        digitalWrite(PIN_LUZ_ROJA, LOW);
        digitalWrite(PIN_LUZ_VERDE, HIGH);
        digitalWrite(PIN_LUZ_BLANCA, LOW);
        digitalWrite(PIN_LUZ_AMARILLA, LOW);
        Serial.println("OK:PILOT:GREEN");
    } else if (strcmp(color, "WHITE") == 0) {
        digitalWrite(PIN_LUZ_ROJA, LOW);
        digitalWrite(PIN_LUZ_VERDE, LOW);
        digitalWrite(PIN_LUZ_BLANCA, HIGH);
        digitalWrite(PIN_LUZ_AMARILLA, LOW);
        Serial.println("OK:PILOT:WHITE");
    } else if (strcmp(color, "YELLOW") == 0) {
        digitalWrite(PIN_LUZ_ROJA, LOW);
        digitalWrite(PIN_LUZ_VERDE, LOW);
        digitalWrite(PIN_LUZ_BLANCA, LOW);
        digitalWrite(PIN_LUZ_AMARILLA, HIGH);
        Serial.println("OK:PILOT:YELLOW");
    } else {
        Serial.println("ERR:INVALID_CMD");
    }
}

/**
 * Extensión y Rearmado de Pulso Continuo:
 * Si el canal ya se encuentra activo (canales[canal].activo == true), refresca
 * tiempoActivacion = millis() sin apagar el pin físico, logrando una descarga
 * de aire ininterrumpida ante defectos sucesivos cercanos.
 */
void dispararCanal(uint8_t canal) {
    if (canales[canal].activo) {
        canales[canal].tiempoActivacion = millis();
        return;
    }

    canales[canal].activo = true;
    canales[canal].tiempoActivacion = millis();
    canales[canal].pendienteVerificacionPresion = true;

    // Encender electroválvula física
    digitalWrite(canales[canal].pin, HIGH);
}

void desactivarTodosLosCanales() {
    for (uint8_t i = 0; i < NUM_CANALES; i++) {
        digitalWrite(canales[i].pin, LOW);
        canales[i].activo = false;
        canales[i].pendienteVerificacionPresion = false;
    }
}

bool verificarPresionCanal(uint8_t canal) {
    uint16_t raw = (uint16_t)analogRead(PINES_PRESION[canal]);
    float vAdc = ((float)raw / 4095.0f) * 3.3f;
    float vSensor = vAdc / FACTOR_DIVISOR_PRESION;
    float presionBar = ((vSensor - 0.5f) / 4.0f) * 5.0f;

    if (vSensor < UMBRAL_SENSOR_DESCONECTADO_V || presionBar < UMBRAL_PRESION_MIN_BAR) {
        return false;
    }
    return true;
}

void actualizarTemporizadores() {
    unsigned long ahora = millis();

    for (uint8_t i = 0; i < NUM_CANALES; i++) {
        if (canales[i].activo) {
            if (ahora - canales[i].tiempoActivacion >= TIEMPO_PULSO_DEFAULT_MS) {
                // Apagar electroválvula tras expirar tiempo acumulado del pulso
                digitalWrite(canales[i].pin, LOW);
                canales[i].activo = false;

                if (canales[i].pendienteVerificacionPresion) {
                    canales[i].pendienteVerificacionPresion = false;
                    if (!verificarPresionCanal(i)) {
                        Serial.print("ERR:PRESSURE_FAULT_CH_");
                        Serial.println(i);
                    } else {
                        Serial.print("OK:");
                        Serial.println(i);
                    }
                }
            }
        }
    }
}
