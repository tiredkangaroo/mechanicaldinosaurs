package main

import "os"

var MECHANICAL_DINOSAURS_DATA = os.Getenv("MECHANICAL_DINOSAURS_DATA")
var API_SECRET = os.Getenv("API_SECRET")
var PORT = os.Getenv("PORT")

// where VMs reach their shared folders. the host defaults to this machine's address
// on libvirt's default network (virbr0), so only VMs are meant to get to it.
var SHARED_FOLDERS_HOST = os.Getenv("SHARED_FOLDERS_HOST")
var SHARED_FOLDERS_PORT = envOr("SHARED_FOLDERS_PORT", "6338")

func envOr(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}
