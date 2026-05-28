#include <stdio.h>

#include "FreeRTOS.h"
#include "hardware/adc.h"
#include "hardware/dma.h"
#include "pico/multicore.h"
#include "pico/stdlib.h"
#include "semphr.h"
#include "task.h"

// Channel 0 is GPIO26
#define CAPTURE_CHANNEL 0
#define CAPTURE_DEPTH 8*16000
#define ADC_CLOCK_HZ 48000000.0f
#define ADC_SAMPLE_RATE_HZ 16000.0f

#define LED 16

uint8_t capture_buf[CAPTURE_DEPTH];

void adc_task(void* pvParameters) {
    gpio_init(LED);
    gpio_set_dir(LED, GPIO_OUT);

    // Init GPIO for analogue use: hi-Z, no pulls, disable digital input buffer.
    adc_gpio_init(26 + CAPTURE_CHANNEL);

    adc_init();
    adc_select_input(CAPTURE_CHANNEL);
    adc_fifo_setup(
        true,   // Write each completed conversion to the sample FIFO
        true,   // Enable DMA data request (DREQ)
        1,      // DREQ (and IRQ) asserted when at least 1 sample present
        false,  // We won't see the ERR bit because of 8 bit reads; disable.
        true    // Shift each sample to 8 bits when pushing to FIFO
    );

    // ADC sample rate: Fs = ADC clock / (clkdiv + 1)
    adc_set_clkdiv((ADC_CLOCK_HZ / ADC_SAMPLE_RATE_HZ) - 1.0f);

    for (;;) {
        printf("Arming DMA\n");
        for (int i = 0; i < 5; i++){
            gpio_put(LED, 1);
            vTaskDelay(300-i*40);
            gpio_put(LED, 0);
            vTaskDelay(300-i*40);
        }

        // Set up the DMA to start transferring data as soon as it appears in
        // FIFO
        uint dma_chan = dma_claim_unused_channel(true);
        dma_channel_config cfg = dma_channel_get_default_config(dma_chan);

        // Reading from constant address, writing to incrementing byte addresses
        channel_config_set_transfer_data_size(&cfg, DMA_SIZE_8);
        channel_config_set_read_increment(&cfg, false);
        channel_config_set_write_increment(&cfg, true);

        // Pace transfers based on availability of ADC samples
        channel_config_set_dreq(&cfg, DREQ_ADC);
        gpio_put(LED, 1);
        dma_channel_configure(dma_chan, &cfg,
                              capture_buf,    // dst
                              &adc_hw->fifo,  // src
                              CAPTURE_DEPTH,  // transfer count
                              true            // start immediately
        );

        printf("Starting capture\n");
        adc_run(true);

        // Once DMA finishes, stop any new conversions from starting, and clean
        // up the FIFO in case the ADC was still mid-conversion.
        dma_channel_wait_for_finish_blocking(dma_chan);
        printf("Capture finished\n");
        gpio_put(LED, 0);

        adc_run(false);
        adc_fifo_drain();

        printf("Meta: sample_rate=%u data_len=%u\n", (unsigned int)ADC_SAMPLE_RATE_HZ, (unsigned int)CAPTURE_DEPTH);

        for (int i = 0; i < CAPTURE_DEPTH; i++) {
            printf("%d ", capture_buf[i]);
        }
        printf("\n");

        dma_channel_unclaim(dma_chan);
    }
}

int main(void) {
    stdio_init_all();

    xTaskCreate(adc_task, "adc task", 1024, NULL, 1, NULL);

    vTaskStartScheduler();

    // Should never reach here
    for (;;);
}
