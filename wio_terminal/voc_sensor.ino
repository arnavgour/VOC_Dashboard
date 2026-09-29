/*
 * Flash THIS sketch onto the Wio Terminal (Arduino IDE → Seeed Wio Terminal).
 *
 * One firmware does both jobs:
 *   - USB CSV samples for the dashboard:  temp,humd,pres,co2,voc1,voc2,no2,eth,co
 *   - LCD commands from the PC (Classify tab / display.py)
 *
 *   LCD,on              screen on, "Listening"
 *   LCD,off             backlight off
 *   LCD,Hello World     show that text (display.py)
 *   PRED,coffee,87.3    dashboard prediction
 *   PRED,Arnav 87.3%    display.py prediction
 *
 * Do not flash a display-only sketch. Those reply "OK" and never send sensor CSV,
 * so the dashboard graphs stay empty. Close Arduino Serial Monitor and display.py
 * before starting the Python app — USB serial is exclusive.
 *
 * Replace readSensors() with your real Grove / BME / SGP / MiCS reads.
 */

#include "TFT_eSPI.h"

#ifndef LCD_BACKLIGHT
#define LCD_BACKLIGHT 72
#endif

const unsigned long SAMPLE_INTERVAL_MS = 500;  // 2 Hz

TFT_eSPI tft;
bool lcdOn = false;
String lastPredItem = "";
float lastPredConf = -1;

struct Reading {
  float temp;
  float humd;
  float pres;
  float co2;
  float voc1;
  float voc2;
  float no2;
  float eth;
  float co;
};

void readSensors(Reading &r) {
  // TODO: paste the sensor reads from your working VOC sketch here.
  // Dummy values only prove that USB CSV and the LCD share one firmware.
  r.temp = 30.21;
  r.humd = 41.10;
  r.pres = 101.75;
  r.co2  = 400;
  r.voc1 = 37;
  r.voc2 = 1.08;
  r.no2  = 0.81;
  r.eth  = 0.63;
  r.co   = 0.90;
}

void setBacklight(bool on) {
  pinMode(LCD_BACKLIGHT, OUTPUT);
  digitalWrite(LCD_BACKLIGHT, on ? HIGH : LOW);
}

void drawClassify(const String &item, float conf) {
  if (!lcdOn) return;
  if (item == lastPredItem && fabs(conf - lastPredConf) < 0.05) return;
  lastPredItem = item;
  lastPredConf = conf;

  tft.fillScreen(TFT_BLACK);
  tft.setTextDatum(TL_DATUM);
  tft.setTextColor(0x7BEF, TFT_BLACK);
  tft.drawString("CLASSIFY", 12, 10, 2);

  String label = item;
  if (label.length() > 18) {
    label = label.substring(0, 17) + ".";
  }
  tft.setTextDatum(MC_DATUM);
  tft.setTextColor(TFT_WHITE, TFT_BLACK);
  tft.drawString(label, 160, 100, 4);

  tft.setTextColor(TFT_CYAN, TFT_BLACK);
  if (conf > 0) {
    tft.drawString(String(conf, 0) + "%", 160, 148, 4);
    int bar = (int)constrain(conf * 2.8, 0.0, 280.0);
    tft.drawRect(20, 200, 280, 16, 0x4208);
    if (bar > 0) tft.fillRect(20, 200, bar, 16, TFT_CYAN);
  }
}

void enableLcd() {
  lcdOn = true;
  lastPredItem = "";
  lastPredConf = -1;
  setBacklight(true);
}

void disableLcd() {
  lcdOn = false;
  lastPredItem = "";
  lastPredConf = -1;
  tft.fillScreen(TFT_BLACK);
  setBacklight(false);
}

float parseConf(String token) {
  token.trim();
  token.replace("%", "");
  return token.toFloat();
}

void handlePred(const String &payload) {
  String item;
  float conf = 0;
  int comma = payload.lastIndexOf(',');
  int space = payload.lastIndexOf(' ');
  if (comma >= 0) {
    item = payload.substring(0, comma);
    conf = parseConf(payload.substring(comma + 1));
  } else if (space >= 0) {
    String maybe = payload.substring(space + 1);
    maybe.trim();
    maybe.replace("%", "");
    bool numeric = maybe.length() && (isDigit(maybe.charAt(0)) || maybe.charAt(0) == '.');
    if (numeric) {
      item = payload.substring(0, space);
      conf = maybe.toFloat();
    } else {
      item = payload;
    }
  } else {
    item = payload;
  }
  item.trim();
  if (!lcdOn) enableLcd();
  if (item.length() == 0) item = "Listening";
  drawClassify(item, conf);
}

void handleCommand(const String &line) {
  if (line == "LCD,on") {
    enableLcd();
    drawClassify("Listening", 0);
    return;
  }
  if (line == "LCD,off") {
    disableLcd();
    return;
  }
  if (line.startsWith("LCD,")) {
    String text = line.substring(4);
    text.trim();
    if (text.length() == 0 || text == "on") {
      enableLcd();
      drawClassify("Listening", 0);
      return;
    }
    if (text == "off") {
      disableLcd();
      return;
    }
    enableLcd();
    drawClassify(text, 0);
    return;
  }
  if (line.startsWith("PRED,")) {
    handlePred(line.substring(5));
  }
  // Never Serial.println("OK") — the dashboard would show OK instead of VOC CSV.
}

void pollSerial() {
  static String buf;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (buf.length()) handleCommand(buf);
      buf = "";
    } else if (buf.length() < 96) {
      buf += c;
    }
  }
}

void printCsv(const Reading &r) {
  Serial.print(r.temp, 2); Serial.print(',');
  Serial.print(r.humd, 2); Serial.print(',');
  Serial.print(r.pres, 2); Serial.print(',');
  Serial.print(r.co2,  0); Serial.print(',');
  Serial.print(r.voc1, 0); Serial.print(',');
  Serial.print(r.voc2, 2); Serial.print(',');
  Serial.print(r.no2,  2); Serial.print(',');
  Serial.print(r.eth,  2); Serial.print(',');
  Serial.println(r.co, 2);
}

void setup() {
  tft.begin();
  tft.setRotation(3);
  tft.fillScreen(TFT_BLACK);
  setBacklight(false);

  Serial.begin(115200);
  unsigned long t0 = millis();
  while (!Serial && millis() - t0 < 4000) {
    delay(10);
  }
  delay(100);
  Serial.println("temp,humd,pres,co2,voc1,voc2,no2,eth,co");
}

void loop() {
  pollSerial();

  static unsigned long last = 0;
  unsigned long now = millis();
  if (now - last < SAMPLE_INTERVAL_MS) {
    return;
  }
  last = now;

  Reading r;
  readSensors(r);
  pollSerial();
  printCsv(r);
}
