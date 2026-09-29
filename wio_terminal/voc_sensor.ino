/*
 * Flash THIS sketch onto the Wio Terminal (Arduino IDE → Seeed Wio Terminal).
 *
 * USB CSV for the dashboard:
 *   temp,humd,pres,co2,voc1,voc2,no2,eth,co
 *
 * LCD protocol (same as lcd_control.py). Python owns USB, so do not open
 * Serial Monitor or lcd_control.py while the dashboard is running.
 *
 *   DISPLAY_ON / DISPLAY_OFF   backlight
 *   TAKEOVER / RELEASE         Python owns the screen
 *   PING                       keep TAKEOVER alive (timeout ~5s without ping)
 *   CLEAR                      blank
 *   TEXT:<row 0-8>:<text>      ~26 chars
 *   MSG:<text>                 13-char status line
 *
 * Replace readSensors() with your real Grove / BME / SGP / MiCS reads.
 */

#include "TFT_eSPI.h"

#ifndef LCD_BACKLIGHT
#define LCD_BACKLIGHT 72
#endif

const unsigned long SAMPLE_INTERVAL_MS = 500;
const unsigned long PING_TIMEOUT_MS = 5000;
const int TEXT_ROWS = 9;
const int TEXT_COLS = 26;
const int ROW_H = 24;
const int ROW_X = 8;
const int ROW_Y0 = 8;

TFT_eSPI tft;
bool backlightOn = false;
bool pythonOwned = false;
unsigned long lastPing = 0;
String screenLines[TEXT_ROWS];
String lastMsg = "";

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
  backlightOn = on;
  pinMode(LCD_BACKLIGHT, OUTPUT);
  digitalWrite(LCD_BACKLIGHT, on ? HIGH : LOW);
}

void paintRow(int row) {
  if (row < 0 || row >= TEXT_ROWS) return;
  int y = ROW_Y0 + row * ROW_H;
  tft.fillRect(0, y, 320, ROW_H, TFT_BLACK);
  tft.setTextDatum(TL_DATUM);
  tft.setTextColor(TFT_WHITE, TFT_BLACK);
  tft.drawString(screenLines[row], ROW_X, y + 4, 2);
}

void paintAll() {
  tft.fillScreen(TFT_BLACK);
  for (int i = 0; i < TEXT_ROWS; i++) {
    paintRow(i);
  }
}

void clearLines() {
  for (int i = 0; i < TEXT_ROWS; i++) {
    screenLines[i] = "";
  }
}

void displayOn() {
  setBacklight(true);
}

void displayOff() {
  pythonOwned = false;
  lastMsg = "";
  clearLines();
  tft.fillScreen(TFT_BLACK);
  setBacklight(false);
}

void takeover() {
  pythonOwned = true;
  lastPing = millis();
  setBacklight(true);
  paintAll();
}

void release() {
  pythonOwned = false;
}

void drawMsg(const String &text) {
  lastMsg = text.substring(0, 13);
  setBacklight(true);
  tft.fillRect(0, 210, 320, 30, TFT_BLACK);
  tft.setTextDatum(TL_DATUM);
  tft.setTextColor(TFT_CYAN, TFT_BLACK);
  tft.drawString(lastMsg, 8, 216, 2);
}

void handleText(const String &line) {
  int colon = line.indexOf(':', 5);
  if (colon < 0) return;
  int row = line.substring(5, colon).toInt();
  if (row < 0 || row >= TEXT_ROWS) return;
  String text = line.substring(colon + 1);
  if (text.length() > TEXT_COLS) {
    text = text.substring(0, TEXT_COLS);
  }
  screenLines[row] = text;
  if (pythonOwned) {
    paintRow(row);
  }
}

void handleCommand(const String &line) {
  if (line == "DISPLAY_ON" || line == "LCD,on") {
    displayOn();
    return;
  }
  if (line == "DISPLAY_OFF" || line == "LCD,off") {
    displayOff();
    return;
  }
  if (line == "TAKEOVER") {
    takeover();
    return;
  }
  if (line == "RELEASE") {
    release();
    return;
  }
  if (line == "PING") {
    lastPing = millis();
    if (pythonOwned) setBacklight(true);
    return;
  }
  if (line == "CLEAR") {
    clearLines();
    if (pythonOwned || backlightOn) {
      tft.fillScreen(TFT_BLACK);
    }
    return;
  }
  if (line.startsWith("TEXT:")) {
    handleText(line);
    return;
  }
  if (line.startsWith("MSG:")) {
    drawMsg(line.substring(4));
    return;
  }
}

void pollSerial() {
  static String buf;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      if (buf.length()) handleCommand(buf);
      buf = "";
    } else if (buf.length() < 120) {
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
  clearLines();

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

  if (pythonOwned && (millis() - lastPing) > PING_TIMEOUT_MS) {
    release();
  }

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
