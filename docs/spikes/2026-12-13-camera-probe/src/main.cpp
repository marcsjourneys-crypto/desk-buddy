// Camera probe for the Meshnology ESP32-S3-CAM. Prints PSRAM, starts the OV2640 with the
// assumed (Freenove / ESP32-S3-EYE) pin map, and captures QVGA JPEGs. Send 'j' over serial
// to get one frame as base64 between JPEG-BEGIN / JPEG-END lines. Throwaway spike.
#include <Arduino.h>
#include "esp_camera.h"
#include "img_converters.h"
#include "mbedtls/base64.h"

static bool camOk = false;
static esp_err_t initErr = ESP_OK;

static camera_config_t makeConfig() {
  camera_config_t c = {};
  c.pin_pwdn = -1;
  c.pin_reset = -1;
  c.pin_xclk = 15;
  c.pin_sccb_sda = 4;
  c.pin_sccb_scl = 5;
  c.pin_d0 = 11;  // Y2
  c.pin_d1 = 9;   // Y3
  c.pin_d2 = 8;   // Y4
  c.pin_d3 = 10;  // Y5
  c.pin_d4 = 12;  // Y6
  c.pin_d5 = 18;  // Y7
  c.pin_d6 = 17;  // Y8
  c.pin_d7 = 16;  // Y9
  c.pin_vsync = 6;
  c.pin_href = 7;
  c.pin_pclk = 13;
  c.xclk_freq_hz = 20000000;
  c.ledc_timer = LEDC_TIMER_0;
  c.ledc_channel = LEDC_CHANNEL_0;
  c.pixel_format = PIXFORMAT_RGB565;  // the sensor refused JPEG
  c.frame_size = FRAMESIZE_QVGA;
  c.jpeg_quality = 12;
  c.fb_count = 2;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.grab_mode = CAMERA_GRAB_LATEST;
  return c;
}

static void report() {
  Serial.printf("PROBE psram_found=%d psram_size=%u psram_free=%u heap_free=%u\n",
                psramFound(), (unsigned)ESP.getPsramSize(), (unsigned)ESP.getFreePsram(),
                (unsigned)ESP.getFreeHeap());
  if (!camOk) {
    Serial.printf("PROBE camera=failed init_error=0x%x\n", initErr);
    return;
  }
  sensor_t* s = esp_camera_sensor_get();
  camera_sensor_info_t* info = esp_camera_sensor_get_info(&s->id);
  Serial.printf("PROBE camera=ok sensor=%s pid=0x%04X ver=0x%02X midh=0x%02X midl=0x%02X\n",
                info ? info->name : "?", s->id.PID, s->id.VER, s->id.MIDH, s->id.MIDL);
  uint32_t t0 = millis();
  int frames = 0;
  size_t last = 0;
  while (millis() - t0 < 2000) {
    camera_fb_t* fb = esp_camera_fb_get();
    if (!fb) {
      Serial.println("PROBE capture=failed");
      return;
    }
    last = fb->len;
    frames++;
    esp_camera_fb_return(fb);
  }
  Serial.printf("PROBE capture=ok frames_2s=%d last_bytes=%u\n", frames, (unsigned)last);
}

static void sendJpeg() {
  if (!camOk) return;
  camera_fb_t* fb = esp_camera_fb_get();
  if (!fb) {
    Serial.println("PROBE capture=failed");
    return;
  }
  uint8_t* jpg = fb->buf;
  size_t jpgLen = fb->len;
  bool converted = false;
  if (fb->format != PIXFORMAT_JPEG) {
    if (!frame2jpg(fb, 80, &jpg, &jpgLen)) {
      Serial.println("PROBE jpeg_convert=failed");
      esp_camera_fb_return(fb);
      return;
    }
    converted = true;
  }
  size_t outLen = 0;
  mbedtls_base64_encode(nullptr, 0, &outLen, jpg, jpgLen);
  unsigned char* out = (unsigned char*)ps_malloc(outLen + 1);
  if (out && mbedtls_base64_encode(out, outLen + 1, &outLen, jpg, jpgLen) == 0) {
    Serial.printf("JPEG-BEGIN %ux%u %u\n", fb->width, fb->height, (unsigned)jpgLen);
    for (size_t i = 0; i < outLen; i += 76) {
      Serial.write(out + i, min((size_t)76, outLen - i));
      Serial.write('\n');
    }
    Serial.println("JPEG-END");
  }
  free(out);
  if (converted) free(jpg);
  esp_camera_fb_return(fb);
}

void setup() {
  Serial.begin(115200);
  delay(1500);
  Serial.println("PROBE start");
  camera_config_t c = makeConfig();
  initErr = esp_camera_init(&c);
  camOk = (initErr == ESP_OK);
}

void loop() {
  static uint32_t lastReport = 0;
  if (millis() - lastReport > 5000) {
    lastReport = millis();
    report();
  }
  while (Serial.available()) {
    if (Serial.read() == 'j') sendJpeg();
  }
  delay(10);
}
