//go:build !unix

package wasmfunc

import "os"

// The isolated worker requires Linux. Other platforms can still launch the
// executable and receive its explicit isolation-setup failure code.
func workerInterrupted(*os.ProcessState) bool { return false }
