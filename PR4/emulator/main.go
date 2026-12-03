package main

import (
	"fmt"
	"log"
	"net/http"
	"os"
	"time"
)

func main() {
	delay, err := time.ParseDuration(os.Getenv("DELAY_MS") + "ms")
	if err != nil || delay <= 0 {
		log.Fatal("DELAY_MS must be positive")
	}
	routes := http.NewServeMux()
	routes.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, "OK")
	})
	routes.HandleFunc("GET /delay", func(w http.ResponseWriter, r *http.Request) {
		timer := time.NewTimer(delay)
		defer timer.Stop()
		select {
		case <-timer.C:
			fmt.Fprint(w, "OK")
		case <-r.Context().Done():
		}
	})
	server := &http.Server{
		Addr:              ":8081",
		Handler:           routes,
		ReadHeaderTimeout: 5 * time.Second,
		IdleTimeout:       30 * time.Second,
	}
	log.Fatal(server.ListenAndServe())
}
